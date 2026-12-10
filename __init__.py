def generate_audio_lrc_task(col):
    """
    Runs in a background thread via QueryOp, updating the progress label via mw.taskman.run_on_main.
    """
    mw.taskman.run_on_main(lambda: mw.progress.update(label="Searching for review cards..."))
    deck_filter = 'deck:"Kaishi 1.5k"'

    # 1a. Prefer review cards due today (prop:due=0); fall back to tomorrow (prop:due=1) if none found
    due_today_query = f"{deck_filter} prop:due=0".strip()
    review_card_ids = list(col.find_cards(due_today_query))

    if not review_card_ids:
        due_tomorrow_query = f"{deck_filter} prop:due=1".strip()
        review_card_ids = list(col.find_cards(due_tomorrow_query))

    # 1b. Find new cards (excluding suspended ones) and slice the first 10
    new_query = f"{deck_filter} is:new -is:suspended".strip()
    all_new_card_ids = list(col.find_cards(new_query))
    tomorrow_new_card_ids = all_new_card_ids[:10]

    mw.taskman.run_on_main(lambda: mw.progress.update(
        label=f"Found {len(review_card_ids)} reviews and {len(tomorrow_new_card_ids)} new cards."
    ))

    if not review_card_ids and not tomorrow_new_card_ids:
        return {"success": False, "message": "No cards found."}

    media_folder = col.media.dir()
    ffmpeg_executable = "/opt/homebrew/bin/ffmpeg"
    ffprobe_executable = "/opt/homebrew/bin/ffprobe"
    temp_dir = os.path.join(media_folder, "anki_audio_temp")
    os.makedirs(temp_dir, exist_ok=True)

    def extract_audio_items(card_ids_list):
        items = []
        for cid in card_ids_list:
            card = col.get_card(cid)
            stability_days = get_card_stability(card)
            repeat_count = get_repeat_count(stability_days)

            note = card.note()
            fields = dict(zip(note.keys(), note.values()))

            sentence_text = fields.get("Sentence", "").strip()
            sentence_audio_field = fields.get("Sentence Audio", "")

            match = re.search(r"\[sound:(.*?)\]", sentence_audio_field)
            if match:
                filename = match.group(1)
                full_path = os.path.join(media_folder, filename)
                if os.path.exists(full_path):
                    for _ in range(repeat_count):
                        items.append({
                            "path": full_path,
                            "sentence": sentence_text
                        })
        return items

    # 2. Extract playlists separately
    mw.taskman.run_on_main(lambda: mw.progress.update(label="Extracting card audio items..."))
    review_playlist = extract_audio_items(review_card_ids)
    new_playlist = extract_audio_items(tomorrow_new_card_ids)

    if not review_playlist and not new_playlist:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        return {"success": False, "message": "No valid audio files found on disk for these cards."}

    # Create silence assets using ffmpeg
    mw.taskman.run_on_main(lambda: mw.progress.update(label="Creating silence assets..."))
    silence_1s_path = os.path.join(temp_dir, "silence_1s.m4a")
    silence_5s_path = os.path.join(temp_dir, "silence_5s.m4a")

    subprocess.run([
        ffmpeg_executable, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", "1", "-c:a", "aac", "-b:a", "192k", silence_1s_path
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    subprocess.run([
        ffmpeg_executable, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", "5", "-c:a", "aac", "-b:a", "192k", silence_5s_path
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    timestamp_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    downloads_dir = os.path.expanduser("~/Downloads")
    generation_results = {"success": True}

    def process_and_export_playlist(playlist_items, suffix, title_label):
        if not playlist_items:
            return None

        total_items = len(playlist_items)

        # Prepare sentence blocks with trailing silence
        blocks = []
        for i, item in enumerate(playlist_items):
            if i < total_items - 1:
                trailing = silence_1s_path
            else:
                trailing = silence_5s_path

            blocks.append({
                "path": item["path"],
                "sentence": item["sentence"],
                "trailing_silence": trailing
            })

        playlist_sequence = []

        # Merge trailing silence into each sentence file with live progress updates
        for idx, block in enumerate(blocks):
            current_num = idx + 1
            mw.taskman.run_on_main(
                lambda cn=current_num, tn=total_items, tl=title_label: mw.progress.update(
                    label=f"Processing {tl}: segment {cn} of {tn}..."
                )
            )

            combined_path = os.path.join(temp_dir, f"combined_{suffix}_{idx}.m4a")
            subprocess.run([
                ffmpeg_executable, "-y",
                "-i", block["path"],
                "-i", block["trailing_silence"],
                "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[outa]",
                "-map", "[outa]",
                "-c:a", "aac", "-b:a", "192k",
                "-ar", "44100",
                combined_path
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            playlist_sequence.append({
                "path": combined_path,
                "sentence": block["sentence"],
                "is_sentence": True
            })

        mw.taskman.run_on_main(lambda: mw.progress.update(label=f"Merging master track for {title_label}..."))

        # Concatenate into master track for this category
        master_audio = os.path.join(temp_dir, f"master_audio_{suffix}.m4a")
        ffmpeg_cmd = [ffmpeg_executable, "-y"]
        for seq_item in playlist_sequence:
            ffmpeg_cmd.extend(["-i", seq_item["path"]])

        filter_parts = [f"[{i}:a]" for i in range(len(playlist_sequence))]
        filter_str = "".join(filter_parts) + f"concat=n={len(playlist_sequence)}:v=0:a=1[outa]"

        ffmpeg_cmd.extend([
            "-filter_complex", filter_str,
            "-map", "[outa]",
            "-c:a", "aac", "-b:a", "192k",
            "-ar", "44100",
            master_audio
        ])
        subprocess.run(ffmpeg_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Probe durations and build LRC timestamps
        mw.taskman.run_on_main(lambda: mw.progress.update(label=f"Building LRC timestamps for {title_label}..."))
        current_time = 0.0
        lrc_lines = []
        lrc_lines.append(f"[ti:Anki Daily {title_label} - {timestamp_str}]")
        lrc_lines.append("[ar:Anki FSRS]")
        lrc_lines.append("[au:Generated by Anki Add-on]")
        lrc_lines.append("")

        for seq_item in playlist_sequence:
            probe_cmd = [
                ffprobe_executable,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                seq_item["path"]
            ]
            try:
                result = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
                duration = float(result.stdout.strip())
            except Exception:
                duration = 1.0

            start_time = current_time
            end_time = current_time + duration
            current_time = end_time

            if seq_item["is_sentence"]:
                clean_sentence = re.sub(r'<[^>]+>', '', seq_item["sentence"]).strip()
                timestamp_tag = format_duration_lrc(start_time)
                lrc_lines.append(f"{timestamp_tag}{clean_sentence}")

        # Save files to Downloads
        output_audio = os.path.join(downloads_dir, f"{timestamp_str}_{suffix}.m4a")
        output_lrc = os.path.join(downloads_dir, f"{timestamp_str}_{suffix}.lrc")

        try:
            shutil.copy(master_audio, output_audio)
            with open(output_lrc, "w", encoding="utf-8") as f:
                f.write("\n".join(lrc_lines))
        except Exception as e:
            raise Exception(f"Error saving {suffix} files to Downloads: {e}")

        return {"audio": output_audio, "lrc": output_lrc}

    try:
        if review_playlist:
            generation_results["review"] = process_and_export_playlist(review_playlist, "reviews", "Review Cards")
        if new_playlist:
            generation_results["new"] = process_and_export_playlist(new_playlist, "new", "New Cards")
    except Exception as e:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        return {"success": False, "message": str(e)}

    if os.path.exists(temp_dir):
        shutil.rmtree(temp_dir)

    return generation_results
