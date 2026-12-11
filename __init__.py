import os
import re
import subprocess
import datetime
import json
import shutil
import html
from aqt import mw
from aqt.qt import (
    QAction,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    qconnect,
)
from aqt.utils import showInfo
from aqt.operations import QueryOp

DEFAULT_CONFIG = {
    "last_deck": "Kaishi 1.5k",
    "new_card_limit": 10,
    "sentence_field": "Sentence",
    "audio_field": "Sentence Audio",
    "silence_between_seconds": 1.0,
}


def load_addon_config():
    cfg = mw.addonManager.getConfig(__name__) or {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    return merged


def save_addon_config(cfg):
    mw.addonManager.writeConfig(__name__, cfg)


def escape_deck_query(deck_name):
    escaped = deck_name.replace("\\", "\\\\").replace('"', '\\"')
    return f'deck:"{escaped}"'


def get_fields_for_deck(col, deck_name):
    """
    Collects field names from note types present in `deck_name`,
    falling back to all note types in the collection if empty.
    """
    ordered_fields = []
    seen = set()

    def add_fields_from_model(model):
        for fld in model.get("flds", []):
            name = fld.get("name")
            if name and name not in seen:
                seen.add(name)
                ordered_fields.append(name)

    try:
        card_ids = col.find_cards(escape_deck_query(deck_name))
        model_ids = set()
        for cid in card_ids[:200]:
            card = col.get_card(cid)
            note = card.note()
            model_ids.add(note.mid)

        for mid in model_ids:
            model = col.models.get(mid)
            if model:
                add_fields_from_model(model)
    except Exception as e:
        print(f"Error reading fields for deck {deck_name}: {e}")

    if not ordered_fields:
        for model in col.models.all():
            add_fields_from_model(model)

    for fallback in ("Sentence", "Sentence Audio"):
        if fallback not in seen:
            seen.add(fallback)
            ordered_fields.append(fallback)

    return ordered_fields


def get_card_stability(card):
    """
    Safely extracts FSRS stability (in days) from the card's internal database data field.
    """
    try:
        card_data = getattr(card, "data", None)
        if card_data:
            if isinstance(card_data, str) and card_data.startswith("{"):
                data_dict = json.loads(card_data)
                if "s" in data_dict:
                    return float(data_dict["s"])
            elif isinstance(card_data, bytes):
                data_dict = json.loads(card_data.decode("utf-8"))
                if "s" in data_dict:
                    return float(data_dict["s"])

        result = mw.col.db.scalar("SELECT data FROM cards WHERE id = ?", card.id)
        if result:
            if isinstance(result, str) and result.startswith("{"):
                data_dict = json.loads(result)
                if "s" in data_dict:
                    return float(data_dict["s"])
            elif isinstance(result, bytes):
                data_dict = json.loads(result.decode("utf-8"))
                if "s" in data_dict:
                    return float(data_dict["s"])
    except Exception as e:
        print(f"Error reading stability for card {card.id}: {e}")

    return None


def get_repeat_count(stability_days):
    """
    Applies your custom repetition rules based on stability in hours/days.
    """
    if stability_days is None:
        return 1

    stability_hours = stability_days * 24.0

    if stability_hours < 0.5:      # less than 30 minutes
        return 10
    elif stability_hours < 1.0:    # less than 1 hour
        return 8
    elif stability_hours < 6.0:    # less than 6 hours
        return 6
    elif stability_hours < 12.0:   # less than 12 hours
        return 4
    elif stability_hours < 24.0:   # less than 24 hours
        return 2
    else:                          # 24 hours or more
        return 1


def format_duration_lrc(seconds):
    """
    Returns a standard LRC timestamp format [mm:ss.xx] (minutes:seconds.hundredths).
    """
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        total_mins = int(hours * 60 + mins)
        return f"[{total_mins:02d}:{secs:05.2f}]"
    return f"[{int(mins):02d}:{secs:05.2f}]"


def generate_audio_lrc_task(
    col,
    deck_name,
    new_card_limit=10,
    sentence_field="Sentence",
    audio_field="Sentence Audio",
    silence_between_seconds=1.0,
):
    """
    Runs in a background thread via QueryOp, updating the progress label via mw.taskman.run_on_main.
    """
    mw.taskman.run_on_main(
        lambda: mw.progress.update(label=f'Searching cards in "{deck_name}"...')
    )
    deck_filter = escape_deck_query(deck_name)

    due_today_query = f"{deck_filter} prop:due=0".strip()
    review_card_ids = list(col.find_cards(due_today_query))

    if not review_card_ids:
        due_tomorrow_query = f"{deck_filter} prop:due=1".strip()
        review_card_ids = list(col.find_cards(due_tomorrow_query))

    if new_card_limit > 0:
        new_query = f"{deck_filter} is:new -is:suspended".strip()
        all_new_card_ids = list(col.find_cards(new_query))
        selected_new_card_ids = all_new_card_ids[:new_card_limit]
    else:
        selected_new_card_ids = []

    mw.taskman.run_on_main(lambda: mw.progress.update(
        label=f"Found {len(review_card_ids)} reviews and {len(selected_new_card_ids)} new cards."
    ))

    if not review_card_ids and not selected_new_card_ids:
        return {"success": False, "message": f'No cards found in "{deck_name}".'}

    media_folder = col.media.dir()
    ffmpeg_executable = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    ffprobe_executable = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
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

            raw_sentence = fields.get(sentence_field, "")
            sentence_text = html.unescape(raw_sentence).strip()
            sentence_audio_field = fields.get(audio_field, "")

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

    mw.taskman.run_on_main(lambda: mw.progress.update(label="Extracting card audio items..."))
    review_playlist = extract_audio_items(review_card_ids)
    new_playlist = extract_audio_items(selected_new_card_ids)

    if not review_playlist and not new_playlist:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        return {
            "success": False,
            "message": f'No valid audio files found in field "{audio_field}" for these cards.',
        }

    mw.taskman.run_on_main(lambda: mw.progress.update(label="Creating silence assets..."))
    silence_between_seconds = max(0.0, float(silence_between_seconds))
    silence_between_path = os.path.join(temp_dir, "silence_between.m4a") if silence_between_seconds > 0 else None
    silence_5s_path = os.path.join(temp_dir, "silence_5s.m4a")

    if silence_between_path:
        subprocess.run([
            ffmpeg_executable, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{silence_between_seconds:g}", "-c:a", "aac", "-b:a", "192k", silence_between_path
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

        blocks = []
        for i, item in enumerate(playlist_items):
            if i < total_items - 1:
                trailing = silence_between_path
            else:
                trailing = silence_5s_path

            blocks.append({
                "path": item["path"],
                "sentence": item["sentence"],
                "trailing_silence": trailing
            })

        playlist_sequence = []

        for idx, block in enumerate(blocks):
            current_num = idx + 1
            mw.taskman.run_on_main(
                lambda cn=current_num, tn=total_items, tl=title_label: mw.progress.update(
                    label=f"Processing {tl}: segment {cn} of {tn}..."
                )
            )

            combined_path = os.path.join(temp_dir, f"combined_{suffix}_{idx}.m4a")
            if block["trailing_silence"]:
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
            else:
                subprocess.run([
                    ffmpeg_executable, "-y",
                    "-i", block["path"],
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

        mw.taskman.run_on_main(lambda: mw.progress.update(label=f"Building LRC timestamps for {title_label}..."))
        current_time = 0.0
        lrc_lines = [
            f"[ti:Anki Daily {title_label} ({deck_name}) - {timestamp_str}]",
            "[ar:Anki FSRS]",
            "[au:Generated by Anki Add-on]",
            "",
        ]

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
            current_time = current_time + duration

            if seq_item["is_sentence"]:
                clean_sentence = re.sub(r"<[^>]+>", "", seq_item["sentence"]).strip()
                timestamp_tag = format_duration_lrc(start_time)
                lrc_lines.append(f"{timestamp_tag}{clean_sentence}")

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


def on_generation_complete(result):
    """
    Triggered safely back on Anki's main thread when background processing finishes.
    """
    if not result:
        return
    if result.get("success"):
        msg = "Success! Created separate audio + LRC files in your Downloads:\n"
        if "review" in result:
            msg += f"\n• Review Cards:\n  - {result['review']['audio']}\n  - {result['review']['lrc']}"
        if "new" in result:
            msg += f"\n• New Cards:\n  - {result['new']['audio']}\n  - {result['new']['lrc']}"
        showInfo(msg)
    else:
        showInfo(result.get("message", "An unknown error occurred."))


def start_generation_with_progress(
    deck_name,
    new_card_limit,
    sentence_field,
    audio_field,
    silence_between_seconds,
):
    if not mw.col:
        showInfo("Anki collection is not loaded.")
        return

    op = QueryOp(
        parent=mw,
        op=lambda col: generate_audio_lrc_task(
            col,
            deck_name=deck_name,
            new_card_limit=new_card_limit,
            sentence_field=sentence_field,
            audio_field=audio_field,
            silence_between_seconds=silence_between_seconds,
        ),
        success=on_generation_complete,
    )
    op.with_progress(label="Preparing generation...").run_in_background()


def prompt_for_export_options():
    if not mw.col:
        showInfo("Anki collection is not loaded.")
        return

    deck_names = sorted([entry.name for entry in mw.col.decks.all_names_and_ids()])
    if not deck_names:
        showInfo("No decks found in collection.")
        return

    cfg = load_addon_config()

    dialog = QDialog(mw)
    dialog.setWindowTitle("Audio + LRC Export Options")
    dialog.setMinimumWidth(420)

    main_layout = QVBoxLayout(dialog)
    form_layout = QFormLayout()

    deck_combo = QComboBox(dialog)
    deck_combo.addItems(deck_names)

    preferred_deck = cfg.get("last_deck")
    if preferred_deck in deck_names:
        deck_combo.setCurrentText(preferred_deck)
    elif "Kaishi 1.5k" in deck_names:
        deck_combo.setCurrentText("Kaishi 1.5k")

    sentence_combo = QComboBox(dialog)
    audio_combo = QComboBox(dialog)

    new_cards_spin = QSpinBox(dialog)
    new_cards_spin.setRange(0, 200)
    new_cards_spin.setSingleStep(5)
    new_cards_spin.setValue(int(cfg.get("new_card_limit", 10)))

    silence_spin = QDoubleSpinBox(dialog)
    silence_spin.setRange(0.0, 30.0)
    silence_spin.setDecimals(1)
    silence_spin.setSingleStep(0.5)
    silence_spin.setSuffix(" s")
    silence_spin.setValue(float(cfg.get("silence_between_seconds", 1.0)))

    def populate_field_combos(selected_deck_name, preferred_sentence=None, preferred_audio=None):
        fields = get_fields_for_deck(mw.col, selected_deck_name)

        current_sentence = preferred_sentence or sentence_combo.currentText() or cfg.get("sentence_field", "Sentence")
        current_audio = preferred_audio or audio_combo.currentText() or cfg.get("audio_field", "Sentence Audio")

        sentence_combo.blockSignals(True)
        audio_combo.blockSignals(True)

        sentence_combo.clear()
        audio_combo.clear()

        sentence_combo.addItems(fields)
        audio_combo.addItems(fields)

        if current_sentence in fields:
            sentence_combo.setCurrentText(current_sentence)
        if current_audio in fields:
            audio_combo.setCurrentText(current_audio)

        sentence_combo.blockSignals(False)
        audio_combo.blockSignals(False)

    populate_field_combos(
        deck_combo.currentText(),
        preferred_sentence=cfg.get("sentence_field"),
        preferred_audio=cfg.get("audio_field"),
    )
    qconnect(deck_combo.currentTextChanged, lambda deck_name: populate_field_combos(deck_name))

    form_layout.addRow(QLabel("Deck:"), deck_combo)
    form_layout.addRow(QLabel("New Cards Limit:"), new_cards_spin)
    form_layout.addRow(QLabel("Silence Between Audio:"), silence_spin)
    form_layout.addRow(QLabel("Sentence Field:"), sentence_combo)
    form_layout.addRow(QLabel("Audio Field:"), audio_combo)

    main_layout.addLayout(form_layout)

    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        dialog,
    )
    qconnect(buttons.accepted, dialog.accept)
    qconnect(buttons.rejected, dialog.reject)
    main_layout.addWidget(buttons)

    if dialog.exec() == QDialog.DialogCode.Accepted:
        selected_deck = deck_combo.currentText()
        selected_limit = new_cards_spin.value()
        selected_silence = silence_spin.value()
        selected_sentence_field = sentence_combo.currentText()
        selected_audio_field = audio_combo.currentText()

        save_addon_config({
            "last_deck": selected_deck,
            "new_card_limit": selected_limit,
            "silence_between_seconds": selected_silence,
            "sentence_field": selected_sentence_field,
            "audio_field": selected_audio_field,
        })

        start_generation_with_progress(
            deck_name=selected_deck,
            new_card_limit=selected_limit,
            sentence_field=selected_sentence_field,
            audio_field=selected_audio_field,
            silence_between_seconds=selected_silence,
        )


action = QAction("Generate Audio + LRC Review Files", mw)
qconnect(action.triggered, prompt_for_export_options)
mw.form.menuTools.addAction(action)
