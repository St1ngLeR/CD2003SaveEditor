from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

APP_TITLE = "Crashday Pre-Alpha 0.65 Save Editor"
PLAYER_MARKER = b"PLAYER\x00"
CCA_EXTENSION = ".cca"
# Per-car payload: one tuning flag byte followed by three color bytes.
# New entries default to tuning disabled and white (FF FF FF).
DEFAULT_TUNING = 0
DEFAULT_COLOR = (0xFF, 0xFF, 0xFF)
MAX_CAR_COUNT = 65535

class SaveFormatError(Exception):
    """Raised when a save file does not match a known layout."""

@dataclass
class CarRecord:
    filename: str
    tuning: int
    color: tuple[int, int, int]

    @classmethod
    def from_payload(cls, filename: str, payload: bytes) -> "CarRecord":
        return cls(filename, payload[0], (payload[1], payload[2], payload[3]))

    def to_payload(self) -> bytes:
        return bytes((self.tuning, *self.color))

    def color_hex(self) -> str:
        return "".join(f"{value:02X}" for value in self.color)

@dataclass
class GarageLayout:
    player_name: str
    marker_offset: int
    header_offset: int
    list_offset: int
    list_end: int
    section_tag: int
    records: list[CarRecord]

class CrashdaySave:
    """Parsed save with byte-preserving edits to the player's garage list."""

    def __init__(self, data: bytes, source_path: Path | None = None) -> None:
        self.original_data = data
        self.source_path = source_path
        self.layout = self._locate_player_garage(data)
        self.records = [CarRecord(r.filename, r.tuning, r.color) for r in self.layout.records]

    @staticmethod
    def _decode_name(raw: bytes) -> str | None:
        if not raw or len(raw) > 260:
            return None
        try:
            name = raw.decode("ascii")
        except UnicodeDecodeError:
            try:
                name = raw.decode("cp1252")
            except UnicodeDecodeError:
                return None
        if not name.lower().endswith(CCA_EXTENSION):
            return None
        if any(ord(ch) < 32 for ch in name) or "/" in name or "\\" in name:
            return None
        return name

    @classmethod
    def _parse_entries(
        cls, data: bytes, offset: int, count: int
    ) -> tuple[list[CarRecord], int] | None:
        if count < 1 or count > MAX_CAR_COUNT:
            return None
        records: list[CarRecord] = []
        pos = offset
        for _ in range(count):
            end = data.find(b"\x00", pos, min(len(data), pos + 261))
            if end < 0:
                return None
            filename = cls._decode_name(data[pos:end])
            if filename is None or end + 5 >= len(data):
                return None
            payload = data[end + 1 : end + 5]
            # Payload: tuning flag (0/1), then three color bytes.
            if payload[0] not in (0, 1):
                return None
            # The save format places a zero separator after the 4-byte per-car payload before the next filename.
            if data[end + 5] != 0:
                return None
            records.append(CarRecord.from_payload(filename, payload))
            pos = end + 6
        return records, pos

    @classmethod
    def _locate_player_garage(cls, data: bytes) -> GarageLayout:
        marker = data.find(PLAYER_MARKER)
        if marker < 0:
            raise SaveFormatError("PLAYER block in file is not found.")

        name_start = marker + len(PLAYER_MARKER)
        # The first PLAYER record has a few zero padding bytes before the actual profile name
        while name_start < len(data) and data[name_start] == 0:
            name_start += 1
        name_end = data.find(b"\x00", name_start)
        if name_end < 0:
            raise SaveFormatError("Failed to read the profile name after the PLAYER block.")
        raw_player_name = data[name_start:name_end]
        try:
            player_name = raw_player_name.decode("cp1252") or "PLAYER"
        except UnicodeDecodeError:
            player_name = "PLAYER"

        # Bound the search to the first PLAYER record. In the supplied save, the garage starts with: 0x06 + uint16 count + repeated entries.
        next_marker = data.find(b"PLAYER", name_end + 1)
        search_end = next_marker if next_marker >= 0 else min(len(data), name_end + 4096)
        search_end = min(search_end, name_end + 4096)

        candidates: list[GarageLayout] = []
        for header in range(name_end + 1, max(name_end + 1, search_end - 3)):
            section_tag = data[header]
            if section_tag != 0x06:
                continue
            count = struct.unpack_from("<H", data, header + 1)[0]
            parsed = cls._parse_entries(data, header + 3, count)
            if parsed is None:
                continue
            records, list_end = parsed
            # Prefer the earliest complete list in the first player record.
            candidates.append(
                GarageLayout(
                    player_name=player_name,
                    marker_offset=marker,
                    header_offset=header,
                    list_offset=header + 3,
                    list_end=list_end,
                    section_tag=section_tag,
                    records=records,
                )
            )

        if not candidates:
            raise SaveFormatError(
                "Could not determine the list of the player's cars.\n\n"
                "The save structure is supported if, following the first "
                "PLAYER block, there is a section 06, a car counter (uint16), "
                "and subsequently entries in the format: \"<name>.cca\" + 4 bytes."
            )
        candidates.sort(key=lambda item: item.header_offset)
        return candidates[0]

    def serialize(self) -> bytes:
        if not self.records:
            raise SaveFormatError("Cars list can't be empty.")

        block = bytearray()
        block.append(self.layout.section_tag)
        block.extend(struct.pack("<H", len(self.records)))
        seen: set[str] = set()
        for record in self.records:
            filename = validate_car_filename(record.filename)
            key = filename.casefold()
            if key in seen:
                raise SaveFormatError(f"Car \"{filename}\" is already on list.")
            seen.add(key)
            try:
                encoded = filename.encode("ascii")
            except UnicodeEncodeError:
                encoded = filename.encode("cp1252")
            if b"\x00" in encoded:
                raise SaveFormatError("The car name contains an invalid character.")
            payload = record.to_payload()
            block.extend(encoded)
            block.append(0)
            block.extend(payload)
            block.append(0)

        start = self.layout.header_offset
        end = self.layout.list_end
        return self.original_data[:start] + bytes(block) + self.original_data[end:]

    def add_files(self, paths: Iterable[Path]) -> tuple[int, list[str]]:
        added = 0
        skipped: list[str] = []
        known = {record.filename.casefold() for record in self.records}
        for path in paths:
            if path.suffix.lower() != CCA_EXTENSION:
                skipped.append(f"Wrong file extension for \"{path.name}\"")
                continue
            name = path.name
            try:
                validate_car_filename(name)
            except ValueError as exc:
                skipped.append(f"{path.name}: {exc}")
                continue
            key = name.casefold()
            if key in known:
                skipped.append(f"Car \"{name}\" is already on list.")
                continue
            # Check that the selected file is readable. CCA definitions are text files; keep the save reference as a filename only.
            try:
                with path.open("rb") as file:
                    first_line = file.readline(256).decode("cp1252", errors="replace").strip()
            except OSError as exc:
                skipped.append(f"{name}: failed to read the file ({exc})")
                continue
            self.records.append(CarRecord(name, DEFAULT_TUNING, DEFAULT_COLOR))
            known.add(key)
            added += 1
        return added, skipped


def validate_car_filename(value: str) -> str:
    value = value.strip().strip('"')
    if not value:
        raise ValueError("Empty file name.")
    if Path(value).name != value or "/" in value or "\\" in value:
        raise ValueError("You only need to specify the filename, without the folder path..")
    if not value.lower().endswith(CCA_EXTENSION):
        raise ValueError("The filename must end with \".cca\".")
    if any(ord(ch) < 32 for ch in value) or "\x00" in value:
        raise ValueError("The file name contains invalid characters.")
    return value


def make_backup_path(path: Path) -> Path:
    candidate = path.with_suffix(path.suffix + ".bak")
    if not candidate.exists():
        return candidate
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return path.with_suffix(path.suffix + f".{stamp}.bak")


def atomic_write(path: Path, payload: bytes) -> Path | None:
    """Write atomically; create a backup if the destination already exists."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        backup = make_backup_path(path)
        shutil.copy2(path, backup)

    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return backup


class CarEditorApp:
    def __init__(self, root: tk.Tk, initial_path: str | None = None) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("800x600")
        self.root.minsize(700, 480)

        self.save: CrashdaySave | None = None
        self.source_path: Path | None = None
        self.output_path: Path | None = None
        self.modified = False

        self.path_var = tk.StringVar(value="File not open")
        self.profile_var = tk.StringVar(value="Profile: -")
        self.count_var = tk.StringVar(value="Cars: 0")
        self.selection_var = tk.StringVar(value="Select a car from the list.")
        self.tuning_var = tk.BooleanVar(value=False)
        self.color_var = tk.StringVar(value="FFFFFF")
        self.status_var = tk.StringVar(value="Open the \".sav\" save file.")

        self._configure_style()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        if initial_path:
            self.open_path(Path(initial_path))

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista" if sys.platform == "win32" else "clam")
        except tk.TclError:
            pass
        style.configure("Title.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Info.TLabel", foreground="#555555")
        style.configure("Accent.TButton", padding=(12, 7))
        style.configure("Treeview", rowheight=27, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        file_bar = ttk.Frame(outer)
        file_bar.pack(fill="x", pady=(0, 9))
        ttk.Button(file_bar, text="Open save file...", command=self.open_dialog).pack(side="left")
        ttk.Button(file_bar, text="Save", command=self.save_default).pack(side="left", padx=(7, 0))
        ttk.Button(file_bar, text="Save as...", command=self.save_as_dialog).pack(side="left", padx=(7, 0))
        ttk.Label(file_bar, textvariable=self.count_var, font=("Segoe UI", 9, "bold")).pack(side="right")

        ttk.Label(outer, textvariable=self.path_var, style="Info.TLabel").pack(anchor="w")
        ttk.Label(outer, textvariable=self.profile_var, style="Info.TLabel").pack(anchor="w", pady=(2, 10))

        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        list_frame = ttk.LabelFrame(body, text="Cars in save", padding=8)
        list_frame.grid(row=0, column=0, sticky="nsew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)

        columns = ("number", "filename", "tuning", "color")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("number", text="#")
        self.tree.heading("filename", text="Car file")
        self.tree.heading("tuning", text="Tuning kit")
        self.tree.heading("color", text="Color")
        self.tree.column("number", width=42, stretch=False, anchor="center")
        self.tree.column("filename", width=300, anchor="w")
        self.tree.column("tuning", width=75, stretch=False, anchor="center")
        self.tree.column("color", width=135, stretch=False, anchor="center")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", self.on_select)

        controls = ttk.Frame(body)
        controls.grid(row=0, column=1, sticky="ns", padx=(12, 0))
        ttk.Button(controls, text="Add \".cca\"...", command=self.add_files, width=19).pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="Add by name...", command=self.add_by_name, width=19).pack(fill="x", pady=(0, 14))
        ttk.Button(controls, text="Remove", command=self.remove_selected, width=19).pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="Move up", command=lambda: self.move_selected(-1), width=19).pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="Move down", command=lambda: self.move_selected(1), width=19).pack(fill="x")

        details = ttk.LabelFrame(outer, text="Selected car settings", padding=8)
        details.pack(fill="x", pady=(10, 0))
        ttk.Label(details, textvariable=self.selection_var).pack(anchor="w", pady=(0, 6))
        edit_row = ttk.Frame(details)
        edit_row.pack(fill="x")
        self.tuning_check = ttk.Checkbutton(
            edit_row,
            text="Enable tuning kit?",
            variable=self.tuning_var,
        )
        self.tuning_check.pack(side="left")
        ttk.Label(edit_row, text="Color:").pack(side="left", padx=(18, 5))
        self.color_entry = ttk.Entry(edit_row, textvariable=self.color_var, width=9)
        self.color_entry.pack(side="left")
        ttk.Button(edit_row, text="Palette...", command=self.choose_color).pack(side="left", padx=(5, 0))
        ttk.Button(edit_row, text="Accept", command=self.apply_record_edits, style="Accent.TButton").pack(side="right")

        self._set_enabled(False)

    def _set_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for child in self.root.winfo_children():
            self._set_widget_buttons(child, state)
        # File-open button must remain available.
        # Directly update the action controls that depend on an open save.
        for widget in self.root.winfo_children():
            self._set_save_buttons(widget, state)
        for control in (getattr(self, "tuning_check", None), getattr(self, "color_entry", None)):
            if control is not None:
                control.configure(state=state)

    def _set_widget_buttons(self, widget: tk.Widget, state: str) -> None:
        for child in widget.winfo_children():
            if isinstance(child, ttk.Button) and child.cget("text") not in ("Open save file...",):
                try:
                    child.configure(state=state)
                except tk.TclError:
                    pass
            self._set_widget_buttons(child, state)

    def _set_save_buttons(self, widget: tk.Widget, state: str) -> None:
        for child in widget.winfo_children():
            if isinstance(child, ttk.Button) and child.cget("text") in ("Save", "Save as..."):
                try:
                    child.configure(state=state)
                except tk.TclError:
                    pass
            self._set_save_buttons(child, state)

    def _confirm_discard(self) -> bool:
        if not self.modified:
            return True
        return messagebox.askyesno(
            "Unsaved changes",
            "Changes to the cars list have not yet been saved. Continue without saving?",
            parent=self.root,
        )

    def open_dialog(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.root,
            title="Open Crashday Pre-Alpha 0.65 save",
            filetypes=(("Crashday save (*.sav)", "*.sav"), ("All files", "*.*")),
        )
        if filename:
            self.open_path(Path(filename))

    def open_path(self, path: Path) -> None:
        if not self._confirm_discard():
            return
        try:
            data = path.read_bytes()
            parsed = CrashdaySave(data, path)
        except (OSError, SaveFormatError) as exc:
            messagebox.showerror("Failed to open the save file", str(exc), parent=self.root)
            return

        self.save = parsed
        self.source_path = path.resolve()
        self.output_path = path.with_name(path.stem + "_edited" + path.suffix)
        self.modified = False
        self.path_var.set(f"Source: {self.source_path}")
        self.profile_var.set(f"Profile: {parsed.layout.player_name}")
        self.status_var.set(
            f"List of vehicles found: {len(parsed.records)} items. Changes are saved separately from the original file."
        )
        self._set_enabled(True)
        self.refresh_list()

    def refresh_list(self, select_index: int | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        if not self.save:
            self.count_var.set("Cars: 0")
            return
        for index, record in enumerate(self.save.records):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(index + 1, record.filename, "Yes" if record.tuning == 1 else "No", record.color_hex()),
            )
        self.count_var.set(f"Cars: {len(self.save.records)}")
        if select_index is not None and 0 <= select_index < len(self.save.records):
            item = str(select_index)
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)
            self._update_selection(select_index)
        else:
            self.selection_var.set("Select a car from the list.")

    def on_select(self, _event: object = None) -> None:
        selected = self.tree.selection()
        if selected:
            try:
                self._update_selection(int(selected[0]))
            except (ValueError, IndexError):
                pass

    def _update_selection(self, index: int) -> None:
        if not self.save or not (0 <= index < len(self.save.records)):
            self.selection_var.set("Select a car from the list.")
            return
        record = self.save.records[index]
        self.selection_var.set(
            f"Position: {index + 1}    File: {record.filename}    "
            f"Tuning Kit: {record.tuning}    Color: {record.color_hex()}"
        )
        self.tuning_var.set(record.tuning == 1)
        self.color_var.set(record.color_hex())

    def choose_color(self) -> None:
        try:
            current = self._parse_color_hex(self.color_var.get())
            initial = "#" + "".join(f"{value:02X}" for value in current)
        except ValueError:
            initial = "#FFFFFF"
        chosen = colorchooser.askcolor(color=initial, parent=self.root, title="Select car color")
        if chosen and chosen[0]:
            red, green, blue = (int(round(value)) for value in chosen[0])
            self.color_var.set(f"{red:02X}{green:02X}{blue:02X}")

    @staticmethod
    def _parse_color_hex(value: str) -> tuple[int, int, int]:
        cleaned = value.strip().replace("#", "").replace(" ", "").replace("-", "")
        if len(cleaned) != 6:
            raise ValueError("Type 6 HEX-characters, e.g. 123ABC.")
        try:
            return tuple(int(cleaned[offset:offset + 2], 16) for offset in (0, 2, 4))  # type: ignore[return-value]
        except ValueError as exc:
            raise ValueError("Color should have only HEX-characters 0–9 and A–F.") from exc

    def apply_record_edits(self) -> None:
        if not self.save:
            return
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Cars settings", "Select a car from the list.", parent=self.root)
            return
        try:
            color = self._parse_color_hex(self.color_var.get())
        except ValueError as exc:
            messagebox.showerror("Incorrect color", str(exc), parent=self.root)
            return
        record = self.save.records[index]
        tuning = 1 if self.tuning_var.get() else 0
        if record.tuning == tuning and record.color == color:
            return
        record.tuning = tuning
        record.color = color
        self._mark_modified(f"Car settings for \"{record.filename}\" are updated.")
        self.refresh_list(index)

    def _selected_index(self) -> int | None:
        selected = self.tree.selection()
        if not selected:
            return None
        try:
            return int(selected[0])
        except ValueError:
            return None

    def _mark_modified(self, message: str) -> None:
        self.modified = True

    def add_files(self) -> None:
        if not self.save:
            return
        filenames = filedialog.askopenfilenames(
            parent=self.root,
            title="Select car files \".cca\"",
            filetypes=(("Crashday car files (*.cca)", "*.cca"), ("All files", "*.*")),
        )
        if not filenames:
            return
        added, skipped = self.save.add_files(Path(name) for name in filenames)
        if added:
            self._mark_modified(f"Cars added: {added}.")
            self.refresh_list(len(self.save.records) - 1)
        if skipped:
            messagebox.showwarning(
                "Some files are skipped",
                "\n".join(skipped[:20]) + ("\n..." if len(skipped) > 20 else ""),
                parent=self.root,
            )

    def add_by_name(self) -> None:
        if not self.save:
            return
        value = simpledialog.askstring(
            "Add car by name",
            "Type car file name, e.g. \"mycar.cca\":\n"
            "The car must be installed in game.",
            parent=self.root,
        )
        if value is None:
            return
        try:
            filename = validate_car_filename(value)
        except ValueError as exc:
            messagebox.showerror("Incorrect name", str(exc), parent=self.root)
            return
        if any(item.filename.casefold() == filename.casefold() for item in self.save.records):
            messagebox.showinfo("The car is already exists", f"\"{filename}\" is already in the list.", parent=self.root)
            return
        self.save.records.append(CarRecord(filename, DEFAULT_TUNING, DEFAULT_COLOR))
        self._mark_modified(f"Added car \"{filename}\".")
        self.refresh_list(len(self.save.records) - 1)

    def remove_selected(self) -> None:
        if not self.save:
            return
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Remove car", "Select a car from the list.", parent=self.root)
            return
        if len(self.save.records) <= 1:
            messagebox.showwarning(
                "Can't remove the last car",
                "Leave in the garage at least 1 car.",
                parent=self.root,
            )
            return
        name = self.save.records[index].filename
        del self.save.records[index]
        self._mark_modified(f"Car removed \"{name}\".")
        self.refresh_list(min(index, len(self.save.records) - 1))

    def move_selected(self, direction: int) -> None:
        if not self.save:
            return
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Change order", "Select a car from the list.", parent=self.root)
            return
        new_index = index + direction
        if not (0 <= new_index < len(self.save.records)):
            return
        self.save.records[index], self.save.records[new_index] = (
            self.save.records[new_index],
            self.save.records[index],
        )
        self._mark_modified("Car order is changed.")
        self.refresh_list(new_index)

    def save_default(self) -> None:
        if not self.save or not self.output_path:
            return
        self._save_to(self.output_path)

    def save_as_dialog(self) -> None:
        if not self.save:
            return
        initial = self.output_path or self.source_path
        filename = filedialog.asksaveasfilename(
            parent=self.root,
            title="Save changed save game",
            defaultextension=".sav",
            initialdir=str(initial.parent) if initial else None,
            initialfile=initial.name if initial else "save_edited.sav",
            filetypes=(("Crashday save (*.sav)", "*.sav"), ("All files", "*.*")),
        )
        if filename:
            self._save_to(Path(filename))

    def _save_to(self, path: Path) -> None:
        if not self.save:
            return
        try:
            payload = self.save.serialize()
            backup = atomic_write(path, payload)
        except (OSError, SaveFormatError, ValueError) as exc:
            messagebox.showerror("Save error", str(exc), parent=self.root)
            return
        self.output_path = path.resolve()
        self.modified = False
        self.status_var.set(f"Saved: \"{self.output_path}\"")
        if backup:
            messagebox.showinfo(
                "Save",
                f"File saved. The previous version has been saved as a backup:\n{backup}",
                parent=self.root,
            )
        else:
            messagebox.showinfo("Save", f"File saved:\n{self.output_path}", parent=self.root)

    def on_close(self) -> None:
        if self._confirm_discard():
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    initial_path = sys.argv[1] if len(sys.argv) > 1 else None
    CarEditorApp(root, initial_path)
    root.mainloop()


if __name__ == "__main__":
    main()
