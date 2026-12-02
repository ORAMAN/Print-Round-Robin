# -*- coding: utf-8 -*-
"""Tkinter desktop interface for Print Round Robin."""
from __future__ import annotations

import logging
import logging.handlers
import os
import queue
import subprocess
import socket
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import windows
from .config import AppConfig, ConfigStore, PrinterConfig, app_data_dir, reorder_printers
from .engine import RoundRobinEngine
from .theme import ThemeManager


class QueueLogHandler(logging.Handler):
    def __init__(self, target: queue.Queue):
        super().__init__()
        self.target = target

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.target.put_nowait(self.format(record))
        except Exception:
            self.handleError(record)


def configure_logging(target: queue.Queue) -> logging.Logger:
    app_data_dir().mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("PrintRoundRobin")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"
        )
        file_handler = logging.handlers.RotatingFileHandler(
            app_data_dir() / "print_round_robin.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        gui_handler = QueueLogHandler(target)
        gui_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger.addHandler(gui_handler)
    return logger


def _partition_printer_messages(
    errors: list[dict], notices: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Separate supply notices from messages that affect operational state."""
    operational: list[dict] = []
    informational: list[dict] = []
    seen_operational: set[str] = set()
    seen_information: set[str] = set()
    info_phrases = (
        "мало тонера", "тонер почти закончился", "низкий уровень тонера",
        "low toner", "toner low", "мало бумаги", "низкий уровень бумаги",
        "low paper", "paper low",
    )
    for item in [*(errors or []), *(notices or [])]:
        if not isinstance(item, dict):
            continue
        message = str(item.get("text") or "").strip()
        if not message:
            continue
        normalized = message.casefold()
        is_information = (
            str(item.get("severity", "")).casefold() == "info"
            or any(phrase in normalized for phrase in info_phrases)
        )
        target = informational if is_information else operational
        seen = seen_information if is_information else seen_operational
        if normalized not in seen:
            target.append(item)
            seen.add(normalized)
    return operational, informational


def _normalized_percent(value) -> int | None:
    """Return a sane percentage, rejecting missing and out-of-range readings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= 100:
        return None
    return int(round(value))


def _level_color(percent: int | float) -> str:
    """Semantic color scale for remaining toner and paper."""
    if percent >= 50:
        return "#26965b"
    if percent >= 20:
        return "#c79a20"
    if percent >= 10:
        return "#df792b"
    return "#d64c4c"


def _supply_display_name(supply: dict) -> str:
    """Return the supply name and preserve the cartridge model where available."""
    name = str(supply.get("name", "")).strip()
    kind = str(supply.get("kind", "")).casefold()
    model = str(supply.get("model") or supply.get("description") or "").strip()
    is_toner = kind == "toner" or "тонер" in name.casefold() or "toner" in name.casefold()
    if is_toner and model and model.casefold() not in {"toner", "тонер"}:
        if model.casefold() != name.casefold():
            name = f"{name} ({model})"
    return name


def _format_tray_line(tray: dict) -> str:
    """Format a valid tray reading without treating Printer-MIB sentinels as zero."""
    name = str(tray.get("name") or "").strip()
    if not name:
        index = tray.get("input_index")
        name = f"Лоток {index}" if index is not None else "Лоток"

    capacity_unit = tray.get("capacity_unit")
    current = tray.get("current")
    maximum = tray.get("max_capacity")
    percent = _normalized_percent(tray.get("percent"))

    if capacity_unit == 8 and current == -3:
        # RFC 3805: -3 means at least one unit remains; the exact level is unknown.
        line = f"{name}: не менее 1 листа"
    elif capacity_unit == 19:
        if percent is None:
            percent = _normalized_percent(current)
        if percent is None:
            return ""
        line = f"{name}: {percent}%"
    else:
        if (not isinstance(current, int) or isinstance(current, bool) or current < 0
                or not isinstance(maximum, int) or isinstance(maximum, bool) or maximum <= 0):
            return ""
        if percent is None:
            percent = max(0, min(100, int(round(current * 100 / maximum))))
        unit = str(tray.get("unit") or "ед.").strip()
        line = f"{name}: {current}/{maximum}"
        if unit:
            line += f" {unit}"
        line += f" ({percent}%)"

    media_name = str(tray.get("media_name") or "").strip()
    if media_name:
        line += f" • {media_name}"
    return line


def _format_supply_line(supply: dict) -> str:
    """Build a compact supply label while keeping the toner cartridge model."""
    name = _supply_display_name(supply)
    if not name or str(supply.get("kind", "")).casefold() == "waste_toner":
        return ""

    status_text = str(supply.get("status_text", "")).strip()
    if status_text:
        return f"{name}: {status_text}"

    percent = _normalized_percent(supply.get("percent"))
    if percent is not None:
        suffix = "заполнение" if supply.get("percent_semantics") == "fill" else ""
        return f"{name}: {percent}%{(' — ' + suffix) if suffix else ''}"
    return name


def _build_printer_meter_items(supplies: list[dict], trays: list[dict]) -> list[dict]:
    """Create colored-bar data only from numeric, meaningful Printer-MIB readings."""
    meters = []
    for supply in supplies or []:
        if str(supply.get("kind", "")).casefold() == "waste_toner":
            continue
        name = _supply_display_name(supply)
        is_toner = (
            str(supply.get("kind", "")).casefold() == "toner"
            or "тонер" in name.casefold() or "toner" in name.casefold()
        )
        percent = _normalized_percent(supply.get("percent"))
        if is_toner and name and percent is not None:
            meters.append({
                "label": name,
                "value": f"{percent}%",
                "percent": percent,
                "kind": "toner",
            })

    for tray in trays or []:
        capacity_unit = tray.get("capacity_unit")
        percent = _normalized_percent(tray.get("percent"))
        current = tray.get("current")
        maximum = tray.get("max_capacity")
        if capacity_unit == 19:
            if percent is None:
                percent = _normalized_percent(current)
            if percent is None:
                continue
            value = f"{percent}%"
        elif capacity_unit == 8 and current == -3:
            # Printer-MIB sentinel: at least one sheet remains; exact level unknown.
            value = "≥1 лист"
            percent = None
        else:
            if (not isinstance(current, int) or isinstance(current, bool) or current < 0
                    or not isinstance(maximum, int) or isinstance(maximum, bool) or maximum <= 0):
                continue
            if percent is None:
                percent = max(0, min(100, int(round(current * 100 / maximum))))
            unit = str(tray.get("unit") or "ед.").strip()
            value = f"{current}/{maximum}"
            if unit:
                value += f" {unit}"
            value += f" · {percent}%"

        name = str(tray.get("name") or "").strip()
        if not name:
            index = tray.get("input_index")
            name = f"Лоток {index}" if index is not None else "Лоток"
        media_name = str(tray.get("media_name") or "").strip()
        if media_name:
            name += f" · {media_name}"
        meters.append({
            "label": name,
            "value": value,
            "percent": percent,
            "kind": "tray",
        })
    return meters


def _printer_meter_display_value(item: dict) -> str:
    """Use a short label on the card; the details dialog keeps the full tray count."""
    percent = _normalized_percent(item.get("percent"))
    if str(item.get("kind", "")).casefold() == "tray" and percent is not None:
        return f"{percent}%"
    return str(item.get("value", ""))


def _packed_sibling(card: dict, preferred_key: str, fallback_key: str):
    """Return a packed sibling suitable for Tkinter's pack(before=...)."""
    preferred = card.get(preferred_key)
    if preferred is not None and preferred.winfo_manager() == "pack":
        return preferred
    return card[fallback_key]


class PrinterDialog(tk.Toplevel):
    def __init__(self, parent, title: str, printer: PrinterConfig | None = None,
                 default_port: int = 9100):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.result: PrinterConfig | None = None
        source = printer or PrinterConfig("Kyocera", "192.168.20.121", default_port)
        self.name_var = tk.StringVar(value=source.name)
        self.host_var = tk.StringVar(value=source.host)
        self.port_var = tk.StringVar(value=str(source.port))
        self.enabled_var = tk.BooleanVar(value=source.enabled)

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        for row, (label, variable) in enumerate((
            ("Название", self.name_var),
            ("IP-адрес", self.host_var),
            ("RAW TCP-порт", self.port_var),
        )):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
            ttk.Entry(body, textvariable=variable, width=34).grid(row=row, column=1, sticky="ew", pady=5)
        ttk.Checkbutton(
            body, text="Участвует в распределении", variable=self.enabled_var
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 12))
        ttk.Label(
            body,
            text=("Драйвер назначается общей виртуальной очереди Windows. "
                  "Физическим устройствам передаётся уже сформированный RAW-поток."),
            wraplength=390, justify="left", style="Muted.TLabel",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 10))
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Сохранить", command=self._save).pack(side="right")
        self.bind("<Return>", lambda _event: self._save())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.grab_set()
        self.wait_visibility()
        self.focus_set()

    def _save(self):
        try:
            result = PrinterConfig(
                name=self.name_var.get(),
                host=self.host_var.get(),
                port=int(self.port_var.get()),
                enabled=self.enabled_var.get(),
            )
            result.validate()
            self.result = result
            self.destroy()
        except Exception as exc:
            messagebox.showerror("Некорректные данные", str(exc), parent=self)


class PrintRoundRobinApp:
    SETTINGS_FIELDS = (
        ("queue_name", "Имя виртуального принтера", str),
        ("port_name", "Имя локального TCP/IP-порта", str),
        ("listener_host", "Локальный адрес приёма", str),
        ("listener_port", "Локальный порт", int),
        ("default_printer_port", "RAW-порт по умолчанию для новых принтеров", int),
        ("connect_timeout", "Таймаут подключения, с", float),
        ("send_timeout", "Таймаут передачи, с", float),
        ("retry_delay", "Повтор при недоступности, с", float),
        ("busy_retry_delay", "Пауза, если принтеры заняты, с", float),
        ("health_interval", "Интервал проверки доступности, с", float),
        ("receive_buffer_size", "Буфер приёма/передачи, байт", int),
        ("max_receivers", "Максимум принимаемых заданий", int),
        ("max_workers", "Параллельные рабочие потоки", int),
    )

    def __init__(self, root: tk.Tk, minimized: bool = False):
        self.root = root
        self.root.title("Print Round Robin — управление печатью")
        self.root.geometry("1600x900")
        self.root.minsize(1100, 650)
        try:
            self.root.state("zoomed")
        except tk.TclError:
            pass
        self.events: queue.Queue = queue.Queue()
        self.log_events: queue.Queue = queue.Queue()
        self.logger = configure_logging(self.log_events)
        self.store = ConfigStore()
        try:
            self.config = self.store.load()
        except Exception as exc:
            messagebox.showerror(
                "Настройки",
                f"Не удалось загрузить сохранённые настройки. Будут созданы значения по умолчанию.\n\n{exc}",
                parent=root,
            )
            self.config = AppConfig()
            self.store.save(self.config)

        self.theme_manager = ThemeManager(self.root, self.config.theme)
        self.printer_cards: dict[str, dict] = {}
        self._latest_printer_rows: dict[str, dict] = {}
        self.engine: RoundRobinEngine | None = None
        self.engine_starting = False
        self.admin_result_path: Path | None = None
        self.admin_action_kind = ""
        self.admin_started_at = 0.0
        self.driver_names: list[str] = []
        self._auto_queue_setup_attempted = False
        self._closing = False

        self._build_style()
        self._build_ui()
        self._load_config_to_controls()
        if self.config.start_with_windows and os.name == "nt":
            try:
                # Replace an older Run entry that may still contain --minimized.
                windows.register_startup(True, minimized=False)
            except Exception as exc:
                self.logger.warning("Не удалось обновить команду автозапуска: %s", exc)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_events)
        self.root.after(250, self._poll_logs)
        self.root.after(1000, self._poll_admin_result)
        self.root.after(300, self._refresh_dashboard)
        self.root.after(300, self._refresh_queue_info)
        self.root.after_idle(self._fit_monitor_panes)
        self.root.after(700, self._fit_monitor_panes)
        self.root.after(400, self.refresh_drivers)
        self.root.after(900, self.check_virtual_queue)
        if minimized:
            self.root.iconify()
        if self.config.auto_start_engine:
            self.root.after(1000, self.start_engine)

    def _build_style(self):
        self.theme_manager.apply(self.config.theme)

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=10, style="App.TFrame")
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="PRINT ROUND ROBIN", style="Title.TLabel").pack(side="left")
        ttk.Label(
            header, text="Windows 10/11  •  Tkinter  •  RAW TCP",
            style="Muted.TLabel",
        ).pack(side="left", padx=16)
        self.engine_badge = ttk.Label(
            header, text="● ОСТАНОВЛЕН", foreground="#a33",
            font=("Segoe UI", 10, "bold"),
        )
        self.engine_badge.pack(side="right")

        toolbar = ttk.Frame(outer)
        toolbar.pack(fill="x", pady=(0, 8))
        self.start_button = ttk.Button(
            toolbar, text="▶ Запустить", style="Main.TButton", command=self.start_engine
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            toolbar, text="■ Остановить", command=self.stop_engine, state="disabled"
        )
        self.stop_button.pack(side="left", padx=(6, 14))
        ttk.Button(toolbar, text="Сохранить настройки", command=self.save_settings).pack(side="left")
        ttk.Button(toolbar, text="Импорт JSON", command=self.import_settings).pack(side="left", padx=6)
        ttk.Button(toolbar, text="Экспорт JSON", command=self.export_settings).pack(side="left")
        ttk.Button(
            toolbar, text="Сброс настроек", style="Danger.TButton",
            command=self.reset_settings,
        ).pack(side="left", padx=(8, 0))
        self.theme_button = ttk.Button(toolbar, text="", command=self.toggle_theme)
        self.theme_button.pack(side="right")
        self._update_theme_button()

        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True)
        self.monitor_tab = ttk.Frame(self.tabs, padding=6)
        self.printers_tab = ttk.Frame(self.tabs, padding=10)
        self.settings_tab = ttk.Frame(self.tabs, padding=10)
        self.windows_tab = ttk.Frame(self.tabs, padding=10)
        self.logs_tab = ttk.Frame(self.tabs, padding=10)
        for tab, title in (
            (self.monitor_tab, "Мониторинг"),
            (self.printers_tab, "Принтеры"),
            (self.settings_tab, "Параметры"),
            (self.windows_tab, "Драйвер и очередь"),
            (self.logs_tab, "Журнал"),
        ):
            self.tabs.add(tab, text=title)

        self._build_monitor()
        self._build_printers()
        self._build_settings()
        self._build_windows_tab()
        self._build_logs()
        self.footer_var = tk.StringVar(value=str(self.store.path))
        ttk.Label(outer, textvariable=self.footer_var, style="App.Muted.TLabel", anchor="w").pack(fill="x", pady=(7, 0))
        self._install_context_menus()

    def _walk_widgets(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self._walk_widgets(child)

    @staticmethod
    def _is_editable_widget(widget) -> bool:
        editable_types = (tk.Entry, tk.Text, tk.Spinbox, ttk.Entry, ttk.Combobox, ttk.Spinbox)
        return isinstance(widget, editable_types)

    def _install_context_menus(self):
        self.text_context_menu = tk.Menu(self.root, tearoff=0)
        self.text_context_menu.add_command(label="Вырезать", command=lambda: self._edit_focused("<<Cut>>"))
        self.text_context_menu.add_command(label="Копировать", command=lambda: self._edit_focused("<<Copy>>"))
        self.text_context_menu.add_command(label="Вставить", command=lambda: self._edit_focused("<<Paste>>"))
        self.text_context_menu.add_command(label="Удалить", command=self._delete_focused_selection)
        self.text_context_menu.add_separator()
        self.text_context_menu.add_command(label="Выделить всё", command=self._select_all_focused)

        for widget in self._walk_widgets(self.root):
            if self._is_editable_widget(widget):
                widget.bind("<Button-3>", self._show_text_context_menu, add="+")
                widget.bind("<Shift-F10>", self._show_text_context_menu, add="+")

        # Global bindings also cover the fields in modal dialogs created later.
        self.root.bind_all("<Button-3>", self._show_text_context_menu, add="+")
        self.root.bind_all("<Shift-F10>", self._show_text_context_menu, add="+")
        self.root.bind_all("<KeyPress>", self._handle_global_edit_shortcuts, add="+")

        self.printer_context_menu = tk.Menu(self.root, tearoff=0)
        self.printer_context_menu.add_command(label="Изменить", command=self.edit_printer)
        self.printer_context_menu.add_separator()
        self.printer_context_menu.add_command(label="Включить выбранные", command=self.enable_selected_printers)
        self.printer_context_menu.add_command(label="Выключить выбранные", command=self.disable_selected_printers)
        self.printer_context_menu.add_command(label="Удалить выбранные", command=self.delete_printer)
        self.printer_context_menu.add_separator()
        self.printer_context_menu.add_command(label="Переместить выше", command=lambda: self.move_selected_printers(-1))
        self.printer_context_menu.add_command(label="Переместить ниже", command=lambda: self.move_selected_printers(1))
        self.printer_context_menu.add_separator()
        self.printer_context_menu.add_command(label="Выделить все", command=self._select_all_printers)
        self.printer_config_tree.bind("<Button-3>", self._show_printer_context_menu, add="+")
        self.printer_config_tree.bind("<Shift-F10>", self._show_printer_keyboard_menu, add="+")

    def _show_text_context_menu(self, event):
        widget = event.widget
        if not self._is_editable_widget(widget):
            return None
        widget.focus_set()
        if str(getattr(event, "keysym", "")) == "F10":
            x = widget.winfo_rootx() + 12
            y = widget.winfo_rooty() + max(12, widget.winfo_height() // 2)
        else:
            x, y = event.x_root, event.y_root
        try:
            self.text_context_menu.tk_popup(x, y)
        finally:
            self.text_context_menu.grab_release()
        return "break"

    def _edit_focused(self, virtual_event: str):
        widget = self.root.focus_get()
        if not self._is_editable_widget(widget):
            return
        try:
            widget.event_generate(virtual_event)
        except tk.TclError:
            pass

    def _select_all_focused(self):
        widget = self.root.focus_get()
        if isinstance(widget, tk.Text):
            widget.tag_add("sel", "1.0", "end-1c")
            widget.mark_set("insert", "end-1c")
            return
        if isinstance(widget, (tk.Entry, tk.Spinbox, ttk.Entry, ttk.Combobox, ttk.Spinbox)):
            try:
                widget.selection_range(0, "end")
                widget.icursor("end")
            except tk.TclError:
                pass

    def _delete_focused_selection(self):
        widget = self.root.focus_get()
        if isinstance(widget, tk.Text):
            try:
                widget.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
            return
        if isinstance(widget, (tk.Entry, tk.Spinbox, ttk.Entry, ttk.Combobox, ttk.Spinbox)):
            try:
                if widget.selection_present():
                    widget.delete("sel.first", "sel.last")
            except tk.TclError:
                pass

    def _handle_global_edit_shortcuts(self, event):
        widget = self.root.focus_get()
        if not self._is_editable_widget(widget):
            return
        control = bool(event.state & 0x4)
        shift = bool(event.state & 0x1)
        keycode = getattr(event, "keycode", 0)
        keysym = str(getattr(event, "keysym", "")).casefold()

        # Windows virtual-key codes keep the physical key position stable
        # across Russian/English layouts; keysyms cover other Tk platforms.
        physical = {
            65: "a", 67: "c", 86: "v", 88: "x",
            45: "insert", 46: "delete",
        }
        key = physical.get(keycode, keysym)
        layout_aliases = {
            "cyrillic_ef": "a", "cyrillic_es": "c", "cyrillic_em": "v",
            "cyrillic_che": "x",
        }
        key = layout_aliases.get(key, key)

        action = None
        if control:
            if key == "a":
                action = "select"
            elif key in ("c", "v", "x", "insert"):
                # Standard Latin shortcuts are already handled by Tk's
                # Entry/Text class bindings. Do not execute them a second
                # time (a duplicate Paste would insert the clipboard twice).
                if keysym in ("c", "v", "x", "insert"):
                    return None
                action = {
                    "c": "<<Copy>>", "v": "<<Paste>>", "x": "<<Cut>>",
                    "insert": "<<Copy>>",
                }.get(key)
        elif shift and key in ("insert", "delete"):
            # In the normal Latin layout Tk handles these bindings itself.
            if keysym in ("insert", "delete"):
                return None
            action = "<<Paste>>" if key == "insert" else "<<Cut>>"

        if action == "select":
            self._select_all_focused()
            return "break"
        if action:
            self._edit_focused(action)
            return "break"
        return None

    def _select_all_printers(self):
        items = self.printer_config_tree.get_children()
        if items:
            self.printer_config_tree.selection_set(*items)

    def _show_printer_context_menu(self, event):
        tree = self.printer_config_tree
        row = tree.identify_row(event.y)
        if row and row not in tree.selection():
            tree.selection_set(row)
            tree.focus(row)
        if tree.selection():
            try:
                self.printer_context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.printer_context_menu.grab_release()
        return "break"

    def _show_printer_keyboard_menu(self, _event):
        tree = self.printer_config_tree
        selected = tree.selection()
        row = selected[0] if selected else tree.focus()
        bbox = tree.bbox(row) if row else ()
        if bbox:
            x = tree.winfo_rootx() + bbox[0]
            y = tree.winfo_rooty() + bbox[1] + bbox[3]
        else:
            x = tree.winfo_rootx() + 20
            y = tree.winfo_rooty() + 40
        try:
            self.printer_context_menu.tk_popup(x, y)
        finally:
            self.printer_context_menu.grab_release()
        return "break"

    def _tree(self, parent, columns, titles, widths):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        ybar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        xbar = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        for col, title, width in zip(columns, titles, widths):
            tree.heading(col, text=title)
            tree.column(col, width=width, minwidth=75, anchor="w")
        tree.tag_configure("ok", foreground="#18733a")
        tree.tag_configure("busy", foreground="#986000")
        tree.tag_configure("error", foreground="#b3261e")
        return tree

    def _build_monitor(self):
        metrics = ttk.Frame(self.monitor_tab)
        metrics.pack(fill="x", pady=(0, 4))
        self.metric_vars = {}
        labels = (
            ("received", "Принято"),
            ("queued", "Ожидает"),
            ("active", "Передаётся"),
            ("completed", "Передано"),
            ("failed", "Ошибки"),
            ("pages", "Страниц*"),
        )
        for col, (key, title) in enumerate(labels):
            card = ttk.LabelFrame(metrics, text=title, padding=5)
            card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 6, 0))
            metrics.columnconfigure(col, weight=1)
            var = tk.StringVar(value="0")
            self.metric_vars[key] = var
            ttk.Label(card, textvariable=var, style="Metric.TLabel").pack()

        ttk.Label(
            self.monitor_tab,
            text="* Сумма распознанных страниц принятых заданий. PDF и PostScript; остальные RAW-форматы не оцениваются.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 3))

        legend = ttk.Frame(self.monitor_tab)
        legend.pack(fill="x", pady=(0, 3))
        self.legend_items = [
            ("ready", "ГОТОВ / ОЖИДАЕТ"),
            ("printing", "ПЕЧАТАЕТ"),
            ("transfer", "ПЕРЕДАЧА"),
            ("warning", "ПРЕДУПРЕЖДЕНИЕ"),
            ("error", "ОШИБКА"),
            ("offline", "НЕТ СВЯЗИ"),
            ("warmup", "ПРОГРЕВ"),
        ]
        for key, caption in self.legend_items:
            item = tk.Frame(legend, bd=0)
            item.pack(side="left", padx=(0, 8))
            dot = tk.Label(item, text="●", font=("Segoe UI", 9, "bold"))
            dot.pack(side="left")
            text = ttk.Label(item, text=caption, style="Muted.TLabel")
            text.pack(side="left", padx=(4, 0))
            self._legend_widgets = getattr(self, "_legend_widgets", [])
            self._legend_widgets.append((key, item, dot))

        split = ttk.Panedwindow(self.monitor_tab, orient="vertical")
        split.pack(fill="both", expand=True)
        self.printer_box = ttk.LabelFrame(split, text="Состояние физических принтеров", padding=3)
        job_box = ttk.LabelFrame(split, text="Задания печати", padding=4)
        split.add(self.printer_box, weight=2)
        split.add(job_box, weight=1)

        self.printer_grid = tk.Frame(
            self.printer_box, bg=self.theme_manager.palette["panel"], bd=0, highlightthickness=0
        )
        self.printer_grid.pack(fill="both", expand=True)
        self.printer_cards = {}
        self.printer_grid_columns = 1
        self.printer_grid_rows = 0
        self._rebuild_printer_cards()
        self.monitor_split = split
        self.monitor_job_box = job_box

        # Отдельная панель показывает фактический ход отправки байтов на RAW TCP.
        self.transfer_box = ttk.LabelFrame(job_box, text="Текущая передача", padding=(6, 3), height=92)
        self.transfer_box.pack(fill="x", pady=(0, 4))
        self.transfer_box.pack_propagate(False)
        self.transfer_rows: dict[str, dict] = {}
        self.transfer_empty = ttk.Label(self.transfer_box, text="Нет активных передач", style="Muted.TLabel")
        self.transfer_empty.pack(fill="x", pady=3)
        self.transfer_overflow = ttk.Label(self.transfer_box, text="", style="Muted.TLabel")
        self.transfer_overflow.pack(fill="x")
        self.job_tree = self._tree(
            job_box,
            ("id", "status", "size", "pages", "printer", "received", "progress"),
            ("ID задания", "Состояние", "Размер", "Страниц", "Принтер", "Принято", "Передача / ошибка"),
            (190, 145, 95, 75, 125, 135, 290),
        )

    def _create_printer_card(self, printer: PrinterConfig, index: int) -> None:
        """Create one large status card; all ten cards remain visible in a 5x2 grid."""
        palette = self.theme_manager.palette
        state_palette = self.theme_manager.status["unknown"]
        frame = tk.Frame(
            self.printer_grid,
            bg=state_palette["bg"],
            highlightbackground=state_palette["border"],
            highlightcolor=state_palette["border"],
            highlightthickness=1,
            bd=0,
            padx=6,
            pady=4,
        )
        columns = max(1, int(getattr(self, "printer_grid_columns", 1)))
        frame.grid(
            row=index // columns, column=index % columns, sticky="nsew",
            padx=3, pady=3,
        )
        header = tk.Frame(frame, bg=state_palette["bg"])
        header.pack(fill="x")
        name_label = tk.Label(
            header, text=printer.name, bg=state_palette["bg"], fg=state_palette["title"],
            font=("Segoe UI", 9, "bold"), anchor="w",
        )
        name_label.pack(side="left", fill="x", expand=True)
        dot_label = tk.Label(
            header, text="●", bg=state_palette["bg"], fg=state_palette["dot"],
            font=("Segoe UI", 11, "bold"),
        )
        dot_label.pack(side="right")
        ip_label = tk.Label(
            header, text=f"{printer.host}:{printer.port}", bg=state_palette["bg"],
            fg=palette["muted"], font=("Segoe UI", 8), anchor="e",
        )
        ip_label.pack(side="right", padx=(6, 8))
        state_label = tk.Label(
            frame, text="ОЖИДАНИЕ ЗАПУСКА", bg=state_palette["bg"],
            fg=state_palette["text"], font=("Segoe UI", 10, "bold"), anchor="w",
        )
        state_label.pack(fill="x", pady=(1, 1))
        detail_label = tk.Label(
            frame, text="Состояние устройства пока не опрашивалось",
            bg=state_palette["bg"], fg=state_palette["text"],
            font=("Segoe UI", 8, "bold"), anchor="w", justify="left",
            wraplength=280,
        )
        detail_label.pack(fill="x")
        notices_label = tk.Label(
            frame, text="", bg=state_palette["bg"],
            fg=self.theme_manager.palette["accent"],
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=280,
        )
        notices_label.pack(fill="x", pady=(1, 0))
        toner_label = tk.Label(
            frame, text="", bg=state_palette["bg"],
            fg=state_palette["text"], font=("Segoe UI", 8), anchor="w",
            justify="left", wraplength=280,
        )
        toner_label.pack(fill="x", pady=(1, 0))
        meter_frame = tk.Frame(frame, bg=state_palette["bg"])
        meter_frame.pack(fill="x", pady=(1, 0))
        footer_label = tk.Label(
            frame, text="Сеть: проверка  •  SNMP: —  •  Заданий: 0",
            bg=state_palette["bg"], fg=palette["muted"],
            font=("Segoe UI", 7), anchor="w", justify="left", wraplength=300,
        )
        footer_label.pack(fill="x", side="bottom", pady=(2, 0))

        card = {
            "frame": frame, "header": header, "name": name_label, "dot": dot_label,
            "ip": ip_label, "state": state_label, "detail": detail_label,
            "notices": notices_label, "toner": toner_label,
            "meter_frame": meter_frame, "meter_rows": [], "footer": footer_label,
            "printer": printer,
        }
        self.printer_cards[printer.host] = card
        for widget in (frame, header, name_label, dot_label, ip_label, state_label,
                       detail_label, notices_label, toner_label, meter_frame, footer_label):
            widget.bind("<Double-Button-1>", lambda _event, host=printer.host: self.show_printer_details(host))
        frame.bind(
            "<Configure>",
            lambda event, current=card: self._resize_printer_card_text(current, event.width),
            add="+",
        )

    def _build_printers(self):
        toolbar = ttk.Frame(self.printers_tab)
        toolbar.pack(fill="x", pady=(0, 8))
        ttk.Button(toolbar, text="Добавить", command=self.add_printer).pack(side="left")
        ttk.Button(toolbar, text="Изменить", command=self.edit_printer).pack(side="left", padx=5)
        ttk.Button(toolbar, text="Удалить выбранные", command=self.delete_printer).pack(side="left")
        ttk.Button(toolbar, text="Включить", command=self.enable_selected_printers).pack(side="left", padx=(8, 3))
        ttk.Button(toolbar, text="Выключить", command=self.disable_selected_printers).pack(side="left", padx=3)
        ttk.Button(toolbar, text="↑ Выше", command=lambda: self.move_selected_printers(-1)).pack(side="left", padx=(8, 3))
        ttk.Button(toolbar, text="↓ Ниже", command=lambda: self.move_selected_printers(1)).pack(side="left", padx=3)
        ttk.Label(
            toolbar, text="Ctrl/Shift — выбор • Alt+↑/↓ — порядок • Сохраните настройки",
            style="Muted.TLabel",
        ).pack(side="right")
        self.printer_config_tree = self._tree(
            self.printers_tab,
            ("enabled", "name", "host", "port"),
            ("Участвует", "Название", "IP-адрес", "RAW TCP-порт"),
            (100, 250, 190, 130),
        )
        self.printer_config_tree.configure(selectmode="extended")
        self.printer_config_tree.bind("<Double-1>", lambda _event: self.edit_printer())
        self.printer_config_tree.bind("<Alt-Up>", self._move_selected_up_key)
        self.printer_config_tree.bind("<Alt-Down>", self._move_selected_down_key)

    def _build_settings(self):
        frame = ttk.Frame(self.settings_tab)
        frame.pack(anchor="nw", fill="both", expand=True)
        self.setting_vars = {}
        for row, (key, title, _kind) in enumerate(self.SETTINGS_FIELDS):
            ttk.Label(frame, text=title).grid(row=row, column=0, sticky="w", padx=(0, 15), pady=4)
            value = tk.StringVar()
            self.setting_vars[key] = value
            ttk.Entry(frame, textvariable=value, width=36).grid(row=row, column=1, sticky="w", pady=4)

        row = len(self.SETTINGS_FIELDS)
        self.auto_start_var = tk.BooleanVar()
        self.windows_startup_var = tk.BooleanVar()
        ttk.Checkbutton(
            frame, text="Автоматически запускать ретранслятор при открытии программы",
            variable=self.auto_start_var,
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Checkbutton(
            frame, text="Запускать программу при входе в Windows (окно откроется развёрнутым)",
            variable=self.windows_startup_var,
        ).grid(row=row + 1, column=0, columnspan=2, sticky="w", pady=4)

        snmp_box = ttk.LabelFrame(frame, text="Мониторинг состояния принтеров (SNMP)", padding=10)
        snmp_box.grid(row=row + 2, column=0, columnspan=3, sticky="ew", pady=(12, 8))
        self.snmp_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(
            snmp_box, text="Получать состояние принтера: бумага, замятия, тонер, крышки, обслуживание",
            variable=self.snmp_enabled_var,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        ttk.Label(snmp_box, text="Версия").grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.snmp_version_var = tk.StringVar()
        ttk.Combobox(snmp_box, textvariable=self.snmp_version_var, values=("2c", "1"),
                     state="readonly", width=7).grid(row=1, column=1, sticky="w", padx=(0, 16))
        ttk.Label(snmp_box, text="Community (read)").grid(row=1, column=2, sticky="w", padx=(0, 6))
        self.snmp_community_var = tk.StringVar()
        ttk.Entry(snmp_box, textvariable=self.snmp_community_var, width=18).grid(row=1, column=3, sticky="w")
        ttk.Label(snmp_box, text="UDP-порт").grid(row=2, column=0, sticky="w", pady=(7, 0))
        self.snmp_port_var = tk.StringVar()
        ttk.Entry(snmp_box, textvariable=self.snmp_port_var, width=9).grid(row=2, column=1, sticky="w", pady=(7, 0))
        ttk.Label(snmp_box, text="Таймаут, с").grid(row=2, column=2, sticky="w", pady=(7, 0))
        self.snmp_timeout_var = tk.StringVar()
        ttk.Entry(snmp_box, textvariable=self.snmp_timeout_var, width=9).grid(row=2, column=3, sticky="w", pady=(7, 0))
        ttk.Label(snmp_box, text="Интервал опроса, с").grid(row=3, column=0, sticky="w", pady=(7, 0))
        self.snmp_interval_var = tk.StringVar()
        ttk.Entry(snmp_box, textvariable=self.snmp_interval_var, width=9).grid(row=3, column=1, sticky="w", pady=(7, 0))
        ttk.Label(
            snmp_box,
            text=("SNMP read-only. Для устройств обычно требуется включить SNMP v1/v2c в веб-интерфейсе Kyocera. "
                  "По умолчанию community — public; при отключённом SNMP будут показываться только доступность TCP "
                  "и задания, но не аппаратные ошибки."),
            wraplength=920, justify="left", style="Muted.TLabel",
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=(9, 0))

        ttk.Label(
            frame,
            text="Программа должна оставаться запущенной, пока требуется печать через виртуальную очередь.",
            style="Muted.TLabel", wraplength=920,
        ).grid(row=row + 3, column=0, columnspan=3, sticky="w", pady=(8, 0))
    def _build_windows_tab(self):
        queue_box = ttk.LabelFrame(self.windows_tab, text="Виртуальная очередь Windows", padding=12)
        queue_box.pack(fill="x", pady=(0, 12))
        self.queue_info_var = tk.StringVar(value="Получение сведений о принтере...")
        ttk.Label(queue_box, textvariable=self.queue_info_var, justify="left").pack(anchor="w")
        self.windows_status_var = tk.StringVar()
        ttk.Label(queue_box, textvariable=self.windows_status_var, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))

        driver_box = ttk.LabelFrame(self.windows_tab, text="Установленный драйвер", padding=12)
        driver_box.pack(fill="x", pady=(0, 12))
        line = ttk.Frame(driver_box)
        line.pack(fill="x")
        ttk.Label(line, text="Драйвер печати:").pack(side="left", padx=(0, 10))
        self.driver_var = tk.StringVar(value=self.config.driver_name)
        self.driver_combo = ttk.Combobox(line, textvariable=self.driver_var, state="readonly", width=70)
        self.driver_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(line, text="Обновить список", command=self.refresh_drivers).pack(side="left", padx=(8, 0))
        ttk.Label(
            driver_box,
            text="Отображаются драйверы, уже установленные в диспетчере печати Windows.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(8, 0))

        self.auto_manage_queue_var = tk.BooleanVar(value=self.config.auto_manage_queue)
        ttk.Checkbutton(
            self.windows_tab,
            text="Автоматически проверять и исправлять виртуальную очередь при запуске и сохранении её параметров (UAC при необходимости)",
            variable=self.auto_manage_queue_var,
        ).pack(anchor="w", pady=(0, 10))

        share_box = ttk.LabelFrame(self.windows_tab, text="Общий сетевой принтер для клиентских компьютеров", padding=12)
        share_box.pack(fill="x", pady=(0, 12))
        self.share_enabled_var = tk.BooleanVar(value=self.config.share_enabled)
        ttk.Checkbutton(
            share_box,
            text="Публиковать виртуальную очередь в локальной сети",
            variable=self.share_enabled_var,
            command=self._update_share_path_hint,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        ttk.Label(share_box, text="Имя общего ресурса:").grid(row=1, column=0, sticky="w", padx=(0, 8))
        self.share_name_var = tk.StringVar(value=self.config.share_name)
        ttk.Entry(share_box, textvariable=self.share_name_var, width=28).grid(row=1, column=1, sticky="w")
        ttk.Label(share_box, text="Имя сервера / IP:").grid(row=1, column=2, sticky="w", padx=(18, 8))
        self.share_server_var = tk.StringVar(value=self.config.share_server)
        ttk.Entry(share_box, textvariable=self.share_server_var, width=28).grid(row=1, column=3, sticky="w")
        self.share_path_var = tk.StringVar()
        ttk.Label(share_box, textvariable=self.share_path_var, style="Muted.TLabel").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(8, 0)
        )
        self.share_name_var.trace_add("write", lambda *_: self._update_share_path_hint())
        self.share_server_var.trace_add("write", lambda *_: self._update_share_path_hint())
        ttk.Label(
            share_box,
            text=("Пустое поле сервера означает имя текущего компьютера. Публикация открывает очередь для сетевого доступа; "
                  "проверьте профиль сети и правила брандмауэра Windows."),
            style="Muted.TLabel", wraplength=980, justify="left",
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))

        actions = ttk.Frame(self.windows_tab)
        actions.pack(fill="x", pady=4)
        ttk.Button(
            actions, text="Настроить виртуальную очередь (UAC)",
            style="Main.TButton", command=self.setup_queue,
        ).pack(side="left")
        ttk.Button(
            actions, text="Создать BAT для клиентских ПК",
            command=self.export_client_installer,
        ).pack(side="left", padx=8)
        ttk.Button(
            actions, text="Проверить конфигурацию",
            command=self.check_virtual_queue,
        ).pack(side="left")
        ttk.Button(
            actions, text="Остановить и удалить старый ретранслятор (UAC)",
            command=self.remove_legacy_task,
        ).pack(side="left", padx=8)
        ttk.Label(
            self.windows_tab,
            text=("На сервере очередь и TCP/IP-порт автоматически сверяются с настройками. При расхождении Windows запросит UAC. "
                  "На клиентских ПК запустите сформированный BAT-файл: он запросит права администратора и подключит общую очередь. "
                  "В организациях с ограничениями Point and Print может потребоваться групповая политика или предварительная установка драйвера."),
            style="Muted.TLabel", wraplength=1000, justify="left",
        ).pack(anchor="w", pady=(12, 0))

    def _update_share_path_hint(self):
        if not hasattr(self, "share_path_var"):
            return
        server = self.share_server_var.get().strip() or socket.gethostname()
        share = self.share_name_var.get().strip()
        if self.share_enabled_var.get() and share:
            self.share_path_var.set(f"Сетевой путь: \\\\{server}\\{share}")
        else:
            self.share_path_var.set("Публикация выключена. Сетевой BAT можно сформировать после включения общего доступа.")

    def _build_logs(self):
        toolbar = ttk.Frame(self.logs_tab)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Button(toolbar, text="Очистить окно", command=self._clear_log_view).pack(side="left")
        ttk.Button(toolbar, text="Открыть файл журнала", command=self.open_log_file).pack(side="left", padx=6)
        self.log_text = tk.Text(self.logs_tab, wrap="none", font=("Consolas", 9), state="disabled")
        ybar = ttk.Scrollbar(self.logs_tab, orient="vertical", command=self.log_text.yview)
        xbar = ttk.Scrollbar(self.logs_tab, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        ybar.pack(side="right", fill="y")
        xbar.pack(side="bottom", fill="x")

    def _load_config_to_controls(self):
        for key, _title, _kind in self.SETTINGS_FIELDS:
            self.setting_vars[key].set(str(getattr(self.config, key)))
        self.auto_start_var.set(self.config.auto_start_engine)
        self.windows_startup_var.set(self.config.start_with_windows)
        self.snmp_enabled_var.set(self.config.snmp_enabled)
        self.snmp_version_var.set(self.config.snmp_version)
        self.snmp_community_var.set(self.config.snmp_community)
        self.snmp_port_var.set(str(self.config.snmp_port))
        self.snmp_timeout_var.set(str(self.config.snmp_timeout))
        self.snmp_interval_var.set(str(self.config.snmp_interval))
        self.driver_var.set(self.config.driver_name)
        self.auto_manage_queue_var.set(self.config.auto_manage_queue)
        self.share_enabled_var.set(self.config.share_enabled)
        self.share_name_var.set(self.config.share_name)
        self.share_server_var.set(self.config.share_server)
        self._update_share_path_hint()
        self.theme_manager.apply(self.config.theme)
        self._update_theme_button()
        self._refresh_printer_config_tree()
        self._rebuild_printer_cards()
        # Native Tk widgets (especially the status legend) are created after
        # the first theme apply. Repaint them once the full widget tree exists.
        self._apply_dashboard_theme()
        self.footer_var.set(f"Настройки: {self.store.path}")

    def _config_from_controls(self) -> AppConfig:
        values = self.config.to_dict()
        values["printers"] = [p.__dict__.copy() for p in self.config.printers]
        for key, _title, kind in self.SETTINGS_FIELDS:
            raw = self.setting_vars[key].get().strip()
            if kind is str:
                values[key] = raw
            elif kind is int:
                values[key] = int(raw)
            else:
                values[key] = float(raw.replace(",", "."))
        values["driver_name"] = self.driver_var.get().strip()
        values["auto_manage_queue"] = bool(self.auto_manage_queue_var.get())
        values["share_enabled"] = bool(self.share_enabled_var.get())
        values["share_name"] = self.share_name_var.get().strip()
        values["share_server"] = self.share_server_var.get().strip()
        values["auto_start_engine"] = bool(self.auto_start_var.get())
        values["start_with_windows"] = bool(self.windows_startup_var.get())
        values["snmp_enabled"] = bool(self.snmp_enabled_var.get())
        values["snmp_version"] = self.snmp_version_var.get().strip() or "2c"
        values["snmp_community"] = self.snmp_community_var.get().strip() or "public"
        values["snmp_port"] = int(self.snmp_port_var.get())
        values["snmp_timeout"] = float(self.snmp_timeout_var.get().replace(",", "."))
        values["snmp_interval"] = float(self.snmp_interval_var.get().replace(",", "."))
        return AppConfig.from_dict(values)
    def save_settings(self, silent: bool = False) -> bool:
        try:
            candidate = self._config_from_controls()
            if self.engine and self.engine.running and candidate.to_dict() != self.config.to_dict():
                if not silent:
                    messagebox.showwarning(
                        "Требуется остановка",
                        "Сначала остановите ретранслятор. Сетевые параметры и список принтеров "
                        "применяются после перезапуска.",
                        parent=self.root,
                    )
                return False
            was_startup = self.config.start_with_windows
            queue_settings = ("queue_name", "port_name", "driver_name", "listener_host",
                              "listener_port", "auto_manage_queue", "share_enabled", "share_name", "share_server")
            queue_settings_changed = any(
                getattr(candidate, key) != getattr(self.config, key) for key in queue_settings
            )
            self.store.save(candidate)
            self.config = candidate
            if queue_settings_changed:
                self._auto_queue_setup_attempted = False
            self.theme_manager.apply(candidate.theme)
            self._update_theme_button()
            self._apply_dashboard_theme()
            if os.name == "nt" and (was_startup != candidate.start_with_windows or candidate.start_with_windows):
                try:
                    windows.register_startup(candidate.start_with_windows, minimized=False)
                except Exception as exc:
                    messagebox.showwarning("Автозапуск", str(exc), parent=self.root)
            self._refresh_printer_config_tree()
            self._update_share_path_hint()
            self.footer_var.set(f"Настройки сохранены: {self.store.path}")
            if queue_settings_changed and os.name == "nt":
                self.root.after(500, self.check_virtual_queue)
            if not silent:
                messagebox.showinfo("Настройки", "Настройки сохранены.", parent=self.root)
            return True
        except Exception as exc:
            if not silent:
                messagebox.showerror("Ошибка настроек", str(exc), parent=self.root)
            return False

    def reset_settings(self):
        if not self._ensure_engine_stopped():
            return
        confirmed = messagebox.askyesno(
            "Сброс настроек",
            "Вернуть настройки приложения к значениям по умолчанию?\n\n"
            "Будут сброшены список и порядок принтеров, параметры ретранслятора, "
            "SNMP и тема оформления.\n\n"
            "Очередь Windows, установленный драйвер, журнал и уже принятые "
            "задания печати не удаляются.",
            icon="warning",
            parent=self.root,
        )
        if not confirmed:
            return

        defaults = AppConfig()
        try:
            self.store.save(defaults)
        except Exception as exc:
            messagebox.showerror("Сброс настроек", f"Не удалось сохранить настройки по умолчанию:\n{exc}", parent=self.root)
            return

        self.config = defaults
        self._load_config_to_controls()
        if os.name == "nt":
            try:
                windows.register_startup(False, minimized=False)
            except Exception as exc:
                self.logger.warning("Не удалось отключить автозапуск после сброса: %s", exc)
                messagebox.showwarning(
                    "Автозапуск",
                    f"Настройки сброшены, но запись автозапуска удалить не удалось:\n{exc}",
                    parent=self.root,
                )
        self.logger.info("Настройки приложения сброшены к значениям по умолчанию.")
        messagebox.showinfo(
            "Сброс настроек",
            "Настройки восстановлены.\n\n"
            "Для применения параметров печати запустите ретранслятор заново. "
            "Настройки виртуальной очереди Windows не менялись.",
            parent=self.root,
        )

    def import_settings(self):
        if self.engine and self.engine.running:
            messagebox.showwarning("Импорт", "Сначала остановите ретранслятор.", parent=self.root)
            return
        filename = filedialog.askopenfilename(
            parent=self.root, title="Импорт настроек",
            filetypes=[("JSON", "*.json"), ("Все файлы", "*.*")],
        )
        if not filename:
            return
        try:
            candidate = ConfigStore.import_from(Path(filename))
            was_startup = self.config.start_with_windows
            self.config = candidate
            self.store.save(candidate)
            if os.name == "nt" and (was_startup != candidate.start_with_windows or candidate.start_with_windows):
                windows.register_startup(candidate.start_with_windows, minimized=False)
            self._load_config_to_controls()
            messagebox.showinfo("Импорт", "Настройки импортированы и сохранены.", parent=self.root)
        except Exception as exc:
            messagebox.showerror("Импорт", str(exc), parent=self.root)

    def export_settings(self):
        if not self.save_settings(silent=True):
            return
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="Экспорт настроек", defaultextension=".json",
            initialfile="PrintRoundRobin_settings.json",
            filetypes=[("JSON", "*.json")],
        )
        if not filename:
            return
        try:
            self.store.export_to(Path(filename), self.config)
            messagebox.showinfo("Экспорт", f"Настройки сохранены:\n{filename}", parent=self.root)
        except Exception as exc:
            messagebox.showerror("Экспорт", str(exc), parent=self.root)

    def _refresh_printer_config_tree(self, selected_hosts: set[str] | None = None):
        if not hasattr(self, "printer_config_tree"):
            return
        for item in self.printer_config_tree.get_children():
            self.printer_config_tree.delete(item)
        selected_ids = []
        for index, printer in enumerate(self.config.printers):
            item_id = str(index)
            self.printer_config_tree.insert(
                "", "end", iid=item_id,
                values=("Да" if printer.enabled else "Нет", printer.name, printer.host, printer.port),
            )
            if selected_hosts and printer.host in selected_hosts:
                selected_ids.append(item_id)
        if selected_ids:
            self.printer_config_tree.selection_set(*selected_ids)
            self.printer_config_tree.focus(selected_ids[0])
            self.printer_config_tree.see(selected_ids[0])
        self._rebuild_printer_cards()

    def _selected_printer_indices(self, warn: bool = True) -> list[int]:
        selected = self.printer_config_tree.selection()
        if not selected:
            if warn:
                messagebox.showwarning("Принтеры", "Сначала выберите принтеры в таблице.", parent=self.root)
            return []
        return sorted(int(item) for item in selected)

    def _selected_printer_index(self) -> int | None:
        indices = self._selected_printer_indices()
        if not indices:
            return None
        if len(indices) != 1:
            messagebox.showwarning(
                "Принтеры", "Для редактирования выберите только один принтер.",
                parent=self.root,
            )
            return None
        return indices[0]

    def _ensure_engine_stopped(self) -> bool:
        if self.engine_starting:
            messagebox.showwarning(
                "Изменение конфигурации",
                "Дождитесь завершения запуска или остановки ретранслятора.",
                parent=self.root,
            )
            return False
        if self.engine and self.engine.running:
            messagebox.showwarning("Изменение конфигурации", "Сначала остановите ретранслятор.", parent=self.root)
            return False
        return True

    def add_printer(self):
        if not self._ensure_engine_stopped():
            return
        dialog = PrinterDialog(self.root, "Добавить принтер", default_port=self.config.default_printer_port)
        self.root.wait_window(dialog)
        if dialog.result:
            if any(p.host == dialog.result.host for p in self.config.printers):
                messagebox.showerror("Принтеры", "Такой IP-адрес уже добавлен.", parent=self.root)
                return
            self.config.printers.append(dialog.result)
            self._refresh_printer_config_tree(selected_hosts={dialog.result.host})

    def edit_printer(self):
        if not self._ensure_engine_stopped():
            return
        index = self._selected_printer_index()
        if index is None:
            return
        dialog = PrinterDialog(self.root, "Изменить принтер", self.config.printers[index])
        self.root.wait_window(dialog)
        if dialog.result:
            if any(i != index and p.host == dialog.result.host for i, p in enumerate(self.config.printers)):
                messagebox.showerror("Принтеры", "Такой IP-адрес уже добавлен.", parent=self.root)
                return
            self.config.printers[index] = dialog.result
            self._refresh_printer_config_tree(selected_hosts={dialog.result.host})

    def delete_printer(self):
        if not self._ensure_engine_stopped():
            return
        indices = self._selected_printer_indices()
        if not indices:
            return
        selected_set = set(indices)
        remaining = [
            printer for index, printer in enumerate(self.config.printers)
            if index not in selected_set
        ]
        if not remaining:
            messagebox.showwarning("Принтеры", "Нельзя удалить все принтеры. Оставьте хотя бы один.", parent=self.root)
            return
        if not any(printer.enabled for printer in remaining):
            messagebox.showwarning(
                "Принтеры",
                "После удаления должен остаться хотя бы один включённый принтер. "
                "Сначала включите устройство, которое хотите сохранить.",
                parent=self.root,
            )
            return
        names = "\n".join(
            f"• {self.config.printers[index].name} ({self.config.printers[index].host})"
            for index in indices
        )
        if messagebox.askyesno(
            "Удаление принтеров",
            f"Удалить выбранные устройства ({len(indices)}):\n\n{names}?",
            parent=self.root,
        ):
            self.config.printers = remaining
            self._refresh_printer_config_tree()

    def enable_selected_printers(self):
        if not self._ensure_engine_stopped():
            return
        indices = self._selected_printer_indices()
        if not indices:
            return
        selected_hosts = {self.config.printers[index].host for index in indices}
        for index in indices:
            self.config.printers[index].enabled = True
        self._refresh_printer_config_tree(selected_hosts=selected_hosts)

    def disable_selected_printers(self):
        if not self._ensure_engine_stopped():
            return
        indices = self._selected_printer_indices()
        if not indices:
            return
        selected_set = set(indices)
        remaining_enabled = any(
            printer.enabled and index not in selected_set
            for index, printer in enumerate(self.config.printers)
        )
        if not remaining_enabled:
            messagebox.showwarning(
                "Принтеры", "Нельзя выключить все устройства. Оставьте хотя бы один принтер включённым.",
                parent=self.root,
            )
            return
        selected_hosts = {self.config.printers[index].host for index in indices}
        for index in indices:
            self.config.printers[index].enabled = False
        self._refresh_printer_config_tree(selected_hosts=selected_hosts)

    def move_selected_printers(self, direction: int):
        if not self._ensure_engine_stopped():
            return
        indices = self._selected_printer_indices()
        if not indices:
            return
        selected_hosts = {self.config.printers[index].host for index in indices}
        reordered = reorder_printers(self.config.printers, selected_hosts, direction)
        if [p.host for p in reordered] == [p.host for p in self.config.printers]:
            return
        self.config.printers = reordered
        self._refresh_printer_config_tree(selected_hosts=selected_hosts)

    def _move_selected_up_key(self, _event):
        self.move_selected_printers(-1)
        return "break"

    def _move_selected_down_key(self, _event):
        self.move_selected_printers(1)
        return "break"

    def refresh_drivers(self):
        self.windows_status_var.set("Получение списка драйверов Windows...")
        def worker():
            try:
                names = windows.list_installed_drivers()
                self.events.put({"type": "drivers", "names": names})
            except Exception as exc:
                self.events.put({"type": "drivers_error", "message": str(exc)})
        threading.Thread(target=worker, name="DriverEnumerator", daemon=True).start()

    def _refresh_queue_info(self):
        def worker():
            try:
                info = windows.get_queue_info(self.config.queue_name)
                self.events.put({"type": "queue_info", "info": info})
            except Exception as exc:
                self.events.put({"type": "queue_info_error", "message": str(exc)})
        threading.Thread(target=worker, name="QueueInspector", daemon=True).start()

    def setup_queue(self):
        if not self._ensure_engine_stopped() or not self.save_settings(silent=True):
            return
        if not self.config.driver_name:
            messagebox.showwarning("Драйвер", "Выберите установленный драйвер Kyocera.", parent=self.root)
            return
        self._launch_queue_setup(automatic=False)

    def _launch_queue_setup(self, automatic: bool = False):
        if self.admin_result_path is not None:
            return
        if automatic and (not self.config.auto_manage_queue or not self.config.driver_name):
            return
        try:
            self.admin_result_path = windows.request_elevated_action({
                "action": "setup_queue", "config": self.config.to_dict()
            })
            self.admin_action_kind = "auto_setup" if automatic else "setup"
            self.admin_started_at = time.monotonic()
            self.windows_status_var.set(
                "Обнаружено расхождение. Ожидание подтверждения UAC для автоматической настройки..."
                if automatic else
                "Ожидание подтверждения UAC и настройки виртуальной очереди..."
            )
            self.logger.info(
                "Запрошена %s настройка виртуальной очереди Windows.",
                "автоматическая" if automatic else "ручная",
            )
        except Exception as exc:
            self.windows_status_var.set("Не удалось запустить настройку виртуальной очереди.")
            self.logger.error("Настройка очереди: %s", exc)
            if not automatic:
                messagebox.showerror("Настройка очереди", str(exc), parent=self.root)

    def check_virtual_queue(self):
        if os.name != "nt" or self.admin_result_path is not None:
            return
        config = self.config
        self.windows_status_var.set("Проверка виртуальной очереди, TCP/IP-порта и сетевой публикации...")
        def worker():
            try:
                result = windows.inspect_virtual_printer(config)
                self.events.put({"type": "queue_inspection", "result": result})
            except Exception as exc:
                self.events.put({"type": "queue_inspection_error", "message": str(exc)})
        threading.Thread(target=worker, name="VirtualQueueInspector", daemon=True).start()

    def _handle_queue_inspection(self, result: dict):
        self._show_queue_info(result.get("queue"))
        issues = result.get("issues") or []
        if result.get("healthy"):
            self.windows_status_var.set("Виртуальная очередь, TCP/IP-порт и параметры публикации соответствуют настройкам.")
            self.logger.info("Проверка виртуальной очереди Windows: конфигурация корректна.")
            return
        detail = " ".join(str(item) for item in issues)
        self.logger.warning("Обнаружено расхождение конфигурации Windows: %s", detail)
        if not self.config.auto_manage_queue:
            self.windows_status_var.set("Автоматическое исправление отключено. " + detail)
            return
        if not self.config.driver_name:
            self.windows_status_var.set("Выберите драйвер на этой вкладке и сохраните настройки. " + detail)
            return
        if self.admin_result_path is not None:
            return
        if not self._auto_queue_setup_attempted:
            self._auto_queue_setup_attempted = True
            self._launch_queue_setup(automatic=True)
        else:
            self.windows_status_var.set("Конфигурация требует исправления. Нажмите «Настроить виртуальную очередь (UAC)». " + detail)

    def export_client_installer(self):
        if not self.save_settings(silent=True):
            return
        if not self.config.share_enabled:
            messagebox.showwarning(
                "Сетевая публикация",
                "Сначала включите «Публиковать виртуальную очередь в локальной сети» и настройте её через UAC.",
                parent=self.root,
            )
            return
        server = self.config.share_server or socket.gethostname()
        destination = filedialog.asksaveasfilename(
            parent=self.root,
            title="Сохранить установщик подключения принтера",
            initialfile=f"Connect_{self.config.share_name}.bat",
            defaultextension=".bat",
            filetypes=[("Командный файл Windows", "*.bat")],
        )
        if not destination:
            return
        try:
            windows.write_client_installer(Path(destination), server, self.config.share_name)
            messagebox.showinfo(
                "Установщик создан",
                f"Файл сохранён:\n{destination}\n\nПередайте его пользователям и запускайте на клиентских ПК после публикации очереди на сервере.",
                parent=self.root,
            )
        except Exception as exc:
            messagebox.showerror("Установщик клиентов", str(exc), parent=self.root)

    def remove_legacy_task(self):
        if not self._ensure_engine_stopped():
            return
        answer = messagebox.askyesno(
            "Старая версия",
            "Будет остановлена и удалена задача планировщика «Kyocera Round Robin Relay», "
            "созданная прежней версией программы. Убедитесь, что старая очередь пуста. Продолжить?",
            parent=self.root,
        )
        if not answer:
            return
        try:
            self.admin_result_path = windows.request_elevated_action({
                "action": "stop_legacy_task", "remove": True
            })
            self.admin_action_kind = "legacy"
            self.admin_started_at = time.monotonic()
            self.windows_status_var.set("Ожидание подтверждения UAC...")
        except Exception as exc:
            messagebox.showerror("Старая версия", str(exc), parent=self.root)

    def _poll_admin_result(self):
        if self.admin_result_path:
            result = windows.read_admin_result(self.admin_result_path)
            if result is not None:
                kind = self.admin_action_kind
                path = self.admin_result_path
                self.admin_result_path = None
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                message = result.get("message", "")
                if result.get("success"):
                    self.windows_status_var.set(message.replace("\n", " • "))
                    if kind == "auto_setup":
                        self.logger.info("Автоматическая настройка очереди завершена: %s", message.replace("\n", " "))
                    else:
                        messagebox.showinfo("Готово", message, parent=self.root)
                    if kind in ("setup", "auto_setup"):
                        self._refresh_queue_info()
                        self.root.after(1200, self.check_virtual_queue)
                else:
                    self.windows_status_var.set("Ошибка административного действия.")
                    self.logger.error("Ошибка административного действия: %s", message)
                    messagebox.showerror("Ошибка", message, parent=self.root)
            elif time.monotonic() - self.admin_started_at > 180:
                self.admin_result_path = None
                self.windows_status_var.set("Действие не завершено: возможно, запрос UAC был отменён.")
        self.root.after(1000, self._poll_admin_result)

    def start_engine(self):
        if self.engine and self.engine.running:
            return
        if self.engine_starting:
            return
        if not self.save_settings(silent=True):
            return
        try:
            config = self._config_from_controls()
            config.validate()
        except Exception as exc:
            messagebox.showerror("Параметры", str(exc), parent=self.root)
            return
        self.config = config
        self.engine_starting = True
        self.start_button.configure(state="disabled")
        warning_color = self.theme_manager.status["warning"]["text"]
        self.engine_badge.configure(text="● ЗАПУСК...", foreground=warning_color)

        def worker():
            try:
                engine = RoundRobinEngine(config, self.events.put)
                self.engine = engine
                engine.start()
                self.events.put({"type": "engine_started"})
            except Exception as exc:
                self.engine = None
                self.events.put({"type": "engine_start_error", "message": str(exc)})
        threading.Thread(target=worker, name="EngineStarter", daemon=True).start()

    def stop_engine(self):
        if not self.engine or not self.engine.running:
            return
        self.stop_button.configure(state="disabled")
        def worker():
            try:
                self.engine.stop()
                self.events.put({"type": "engine_stopped"})
            except Exception as exc:
                self.events.put({"type": "engine_stop_error", "message": str(exc)})
        threading.Thread(target=worker, name="EngineStopper", daemon=True).start()

    def _poll_events(self):
        # Bound each UI tick so event bursts cannot monopolize Tk's thread.
        processed = 0
        max_events_per_tick = 500
        try:
            while processed < max_events_per_tick:
                try:
                    event = self.events.get_nowait()
                except queue.Empty:
                    break

                kind = event.get("type")
                try:
                    if kind == "engine":
                        self._set_engine_state(bool(event.get("running")))
                    elif kind == "engine_started":
                        self.engine_starting = False
                        self._set_engine_state(True)
                    elif kind == "engine_start_error":
                        self.engine_starting = False
                        self.start_button.configure(state="normal")
                        self._set_engine_state(False)
                        messagebox.showerror(
                            "Не удалось запустить ретранслятор",
                            event.get("message", "Неизвестная ошибка") +
                            "\n\nПроверьте, не занят ли локальный TCP-порт предыдущего ретранслятора.",
                            parent=self.root,
                        )
                    elif kind == "engine_stopped":
                        self._set_engine_state(False)
                    elif kind == "engine_stop_error":
                        self.stop_button.configure(state="normal")
                        messagebox.showerror("Остановка", event.get("message", "Ошибка"), parent=self.root)
                    elif kind == "printers":
                        self._update_printer_status(event.get("printers", []))
                    elif kind in ("job", "job_progress", "job_done", "job_failed"):
                        self._update_job_event(event)
                    elif kind == "drivers":
                        self.driver_names = event.get("names", [])
                        self.driver_combo["values"] = self.driver_names
                        if self.config.driver_name in self.driver_names:
                            self.driver_var.set(self.config.driver_name)
                        elif self.driver_names and self.driver_var.get() not in self.driver_names:
                            kyocera = next((n for n in self.driver_names if "kyocera" in n.casefold()), "")
                            self.driver_var.set(kyocera or self.driver_names[0])
                        self.windows_status_var.set(f"Установлено драйверов: {len(self.driver_names)}")
                    elif kind == "drivers_error":
                        self.windows_status_var.set("Не удалось получить драйверы Windows.")
                        self.logger.error("Список драйверов: %s", event.get("message"))
                    elif kind == "queue_info":
                        self._show_queue_info(event.get("info"))
                    elif kind == "queue_info_error":
                        self.queue_info_var.set("Не удалось прочитать сведения об очереди.")
                        self.windows_status_var.set(event.get("message", ""))
                    elif kind == "queue_inspection":
                        self._handle_queue_inspection(event.get("result", {}))
                    elif kind == "queue_inspection_error":
                        self.windows_status_var.set("Проверка очереди Windows не выполнена: " + event.get("message", ""))
                except Exception:
                    # A broken card or unrelated UI action must not terminate
                    # the queue pump; subsequent printer updates still need
                    # to reach Tk's main thread.
                    self.logger.exception("Ошибка обработки события интерфейса: %s", kind)
                finally:
                    self.events.task_done()
                    processed += 1
        finally:
            # Always schedule the next tick, including after unexpected UI errors.
            if not self._closing:
                self.root.after(150, self._poll_events)

    def _set_engine_state(self, running: bool):
        self.engine_starting = False
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")
        state_key = "ready" if running else "offline"
        badge_color = self.theme_manager.status[state_key]["text"]
        self.engine_badge.configure(
            text="● РАБОТАЕТ" if running else "● ОСТАНОВЛЕН",
            foreground=badge_color,
        )
        self.footer_var.set(
            ("Ретранслятор активен" if running else "Ретранслятор остановлен") +
            f"  •  {self.store.path}"
        )

    def _fit_monitor_panes(self):
        """Size the monitoring split from its requested content at startup."""
        if self._closing or not hasattr(self, "monitor_split"):
            return
        try:
            self.root.update_idletasks()
            split_height = self.monitor_split.winfo_height()
            if split_height <= 1:
                return
            printer_height = self.printer_box.winfo_reqheight()
            jobs_height = self.monitor_job_box.winfo_reqheight()
            # Keep both panels usable; allocate remaining height proportionally
            # to their actual content, while respecting available screen space.
            available = max(180, split_height - 8)
            min_printers = min(180, available // 2)
            min_jobs = min(140, available // 3)
            desired = max(min_printers, printer_height)
            desired = min(desired, available - min_jobs)
            if desired > 0:
                self.monitor_split.sashpos(0, desired)
        except (tk.TclError, AttributeError):
            pass

    def _refresh_dashboard(self):
        if self.engine:
            try:
                snapshot = self.engine.snapshot()
                for key in ("received", "queued", "active", "completed", "failed"):
                    self.metric_vars[key].set(str(snapshot.get(key, 0)))
                page_total = snapshot.get("pages")
                self.metric_vars["pages"].set(str(page_total) if page_total is not None else "—")
                for job in snapshot.get("jobs", []):
                    self._upsert_job(job)
            except Exception:
                self.logger.exception("Не удалось обновить мониторинг")
        if not self._closing:
            self.root.after(300, self._refresh_dashboard)

    def _update_printer_status(self, printers: list[dict]):
        self._latest_printer_rows = {row.get("host", ""): row for row in printers if row.get("host")}
        for host, card in self.printer_cards.items():
            try:
                row = self._latest_printer_rows.get(host)
                if row is None:
                    self._paint_printer_card(card, "unknown", "ОЖИДАНИЕ", "Нет свежих данных",
                                             "", "", "Мониторинг ещё не получил ответ")
                    self._update_printer_meters(
                        card, [], self.theme_manager.status["unknown"]["bg"],
                        self.theme_manager.status["unknown"]["text"],
                    )
                    continue
                self._render_printer_card(card, row)
            except Exception:
                # One malformed row must not keep the remaining printer cards gray.
                self.logger.exception("Не удалось обновить карточку принтера %s", host)
                try:
                    self._paint_printer_card(
                        card, "warning", "ОШИБКА ОБНОВЛЕНИЯ",
                        "Данные получены, но карточку не удалось отобразить. Подробности в журнале.",
                        "", "", f"Адрес: {host}",
                    )
                except Exception:
                    self.logger.exception("Не удалось показать резервное состояние карточки %s", host)

    def _render_printer_card(self, card: dict, row: dict) -> None:
        device = row.get("device_status") or {}
        web = row.get("web_status") or {}
        web_available = web.get("web_available") is True
        web_stale = bool(web.get("stale"))
        current_job = row.get("current_job", "")
        tcp_down = row.get("status") == "Недоступен"
        snmp_available = row.get("snmp_available")
        device_stale = bool(device.get("stale"))
        error_messages = [] if device_stale else list(device.get("errors") or [])
        notice_messages = [] if device_stale else list(device.get("notices") or [])
        if not web_stale:
            error_messages.extend(web.get("errors") or [])
            notice_messages.extend(web.get("notices") or [])
        errors, notices = _partition_printer_messages(error_messages, notice_messages)
        state = "unknown"
        title = "СОСТОЯНИЕ НЕИЗВЕСТНО"

        has_critical = any(item.get("severity") == "critical" for item in errors)
        has_warning = any(item.get("severity") == "warning" for item in errors)
        if has_critical:
            state, title = "error", "КРИТИЧЕСКАЯ ОШИБКА"
        elif has_warning:
            state, title = "warning", "ПРЕДУПРЕЖДЕНИЕ"
        elif current_job:
            # Активная передача важнее устаревшего результата TCP-проверки.
            state, title = "transfer", "ПЕРЕДАЁТ ЗАДАНИЕ"
        elif tcp_down and snmp_available is not True and not web_available:
            state, title = "offline", "НЕТ СВЯЗИ"
        elif tcp_down and snmp_available is True:
            state, title = "warning", "RAW-ПОРТ НЕДОСТУПЕН"
        elif self.config.snmp_enabled and snmp_available is False and not web_available:
            state, title = "warning", "SNMP НЕ ОТВЕЧАЕТ"
        elif self.config.snmp_enabled and not device and not web_available:
            state, title = "unknown", "ОПРОС SNMP..."
        elif device or web_available:
            snmp_state = device.get("state") if device and not device_stale else "unknown"
            status_source = device if snmp_state not in (None, "", "unknown") else web
            state = status_source.get("state", "unknown")
            title = {
                "ready": "ГОТОВ • ОЖИДАЕТ",
                "printing": "ПЕЧАТАЕТ",
                "transfer": "ПЕРЕДАЁТ ЗАДАНИЕ",
                "warning": "ПРЕДУПРЕЖДЕНИЕ",
                "error": "КРИТИЧЕСКАЯ ОШИБКА",
                "offline": "НЕТ СВЯЗИ",
                "warmup": "ПРОГРЕВ",
                "unknown": "СОСТОЯНИЕ НЕИЗВЕСТНО",
            }.get(state, "СОСТОЯНИЕ НЕИЗВЕСТНО")
        elif row.get("status") == "Доступен":
            state, title = "unknown", "СЕТЬ ДОСТУПНА"

        error_texts = [str(item.get("text", "")).strip() for item in errors if item.get("text")]
        if error_texts:
            detail = "  •  ".join(error_texts[:2])
            if len(error_texts) > 2:
                detail += f"  (+{len(error_texts) - 2})"
        elif current_job:
            detail = f"Документ: {current_job}"
        elif tcp_down and snmp_available is not True and not web_available:
            detail = "Нет ответа от RAW TCP, SNMP и веб-интерфейса"
        elif tcp_down and snmp_available is True:
            detail = "Устройство отвечает по SNMP, но RAW TCP-порт печати недоступен"
        elif snmp_available is False and not web_available:
            detail = "Сеть доступна, но SNMP не отвечает. Проверьте SNMP v1/v2c и community."
        elif device or web_available:
            detail = (device.get("status_message") if device and not device_stale else "") or web.get("status_message") or "Активных предупреждений нет"
        else:
            detail = "Ожидание данных состояния устройства"

        notice_texts = [str(item.get("text", "")).strip() for item in notices if item.get("text")]
        notices_text = ""
        if notice_texts:
            notices_text = "ⓘ  " + "  •  ".join(notice_texts[:2])
            if len(notice_texts) > 2:
                notices_text += f"  (+{len(notice_texts) - 2})"

        # Показываем только реально обнаруженные расходные материалы.
        # Если модель не публикует их через Printer-MIB, строка остаётся пустой,
        # а не заполняется одинаковым бесполезным сообщением для всех принтеров.
        supplies = [] if device_stale else (device.get("supplies") or [])
        trays = [] if device_stale else (device.get("trays") or [])
        if not supplies and not web_stale:
            supplies = web.get("supplies") or []
        # The waste-toner box is not a reliably measurable consumable on this model.
        supplies = [item for item in supplies if item.get("kind") != "waste_toner"]
        meter_items = _build_printer_meter_items(supplies, trays)
        # Numeric toner levels are shown as colored gauges; keep only other
        # textual supply information here to avoid duplicating the percentage.
        supply_parts = [
            line for item in supplies
            if not (
                (str(item.get("kind", "")).casefold() == "toner"
                 or "тонер" in _supply_display_name(item).casefold()
                 or "toner" in _supply_display_name(item).casefold())
                and _normalized_percent(item.get("percent")) is not None
            )
            for line in [_format_supply_line(item)] if line
        ]
        display_parts = supply_parts[:3]
        if len(supply_parts) > 3:
            display_parts.append(f"(ещё расходных материалов: {len(supply_parts) - 3})")
        supplies_text = "\n".join(display_parts)

        network_text = (
            "RAW →" if current_job else
            "RAW ×" if tcp_down else
            "RAW ✓" if row.get("status") == "Доступен" else
            "RAW …"
        )
        if not self.config.snmp_enabled:
            snmp_text = "SNMP —"
        elif snmp_available is True:
            snmp_text = "SNMP ✓"
        elif snmp_available is False:
            snmp_text = "SNMP ×"
        else:
            snmp_text = "SNMP …"
        if web.get("wsd_available") is True:
            wsd_text = "WSD ✓"
        elif web.get("wsd_available") is False:
            wsd_text = "WSD ×"
        else:
            wsd_text = "WSD …"
        footer = (
            f"{network_text}  •  {snmp_text}  •  {wsd_text}  •  "
            f"Зад.: {row.get('jobs_sent', 0)}"
        )
        self._paint_printer_card(card, state, title, detail, notices_text, supplies_text, footer)
        self._update_printer_meters(
            card, meter_items, self.theme_manager.status.get(
                state, self.theme_manager.status["unknown"]
            )["bg"], self.theme_manager.status.get(
                state, self.theme_manager.status["unknown"]
            )["text"],
        )

    @staticmethod
    def _resize_printer_card_text(card: dict, width: int) -> None:
        """Keep variable-length status and supply text inside its card."""
        wraplength = max(145, int(width) - 18)
        for key in ("detail", "notices", "toner", "footer"):
            try:
                card[key].configure(wraplength=wraplength)
            except tk.TclError:
                pass

    def _create_printer_meter_row(self, parent: tk.Frame) -> dict:
        row_frame = tk.Frame(parent, bg=self.theme_manager.palette["panel"])
        header = tk.Frame(row_frame, bg=self.theme_manager.palette["panel"])
        header.pack(fill="x")
        name_label = tk.Label(
            header, text="", bg=self.theme_manager.palette["panel"],
            fg=self.theme_manager.palette["text"], font=("Segoe UI", 7), anchor="w",
        )
        name_label.pack(side="left", fill="x", expand=True)
        value_label = tk.Label(
            header, text="", bg=self.theme_manager.palette["panel"],
            fg=self.theme_manager.palette["text"], font=("Segoe UI", 7, "bold"), anchor="e",
        )
        value_label.pack(side="right")
        bar = tk.Canvas(
            row_frame, height=4, bd=0, highlightthickness=0,
            bg=self.theme_manager.palette["panel"],
        )
        bar.pack(fill="x", pady=(1, 0))
        meter = {
            "frame": row_frame, "header": header, "name": name_label,
            "value": value_label, "bar": bar, "percent": 0,
            "color": _level_color(0),
        }
        bar.bind("<Configure>", lambda _event, item=meter: self._draw_printer_meter(item))
        return meter

    def _draw_printer_meter(self, meter: dict) -> None:
        canvas = meter["bar"]
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        track = self.theme_manager.palette["progress_track"]
        percent = max(0, min(100, int(meter.get("percent", 0))))
        canvas.delete("all")
        canvas.create_rectangle(0, 0, width, height, fill=track, outline=track)
        fill_width = int(round(width * percent / 100))
        if fill_width > 0:
            canvas.create_rectangle(
                0, 0, fill_width, height,
                fill=meter["color"], outline=meter["color"],
            )

    def _update_printer_meters(
        self, card: dict, items: list[dict], background: str, foreground: str,
    ) -> None:
        parent = card.get("meter_frame")
        if parent is None:
            return
        rows = card.setdefault("meter_rows", [])
        if not items:
            parent.pack_forget()
            return
        parent.configure(bg=background)
        parent.grid_columnconfigure(0, weight=1, uniform="meter")
        parent.grid_columnconfigure(1, weight=1, uniform="meter")
        # Use two compact columns so toner and tray readings do not push the
        # lower cards out of view on a 1920x1080 monitor.
        parent.pack(fill="x", pady=(1, 0), before=card["footer"])
        while len(rows) < len(items):
            rows.append(self._create_printer_meter_row(parent))
        while len(rows) > len(items):
            rows.pop()["frame"].destroy()

        for index, (meter, item) in enumerate(zip(rows, items)):
            percent = _normalized_percent(item.get("percent"))
            color = _level_color(percent) if percent is not None else foreground
            meter["percent"] = percent if percent is not None else 0
            meter["color"] = color
            meter["frame"].configure(bg=background)
            meter["header"].configure(bg=background)
            meter["name"].configure(
                text=item["label"], bg=background, fg=foreground,
            )
            display_value = _printer_meter_display_value(item)
            meter["value"].configure(
                text=display_value, bg=background, fg=color,
            )
            meter["bar"].configure(bg=background)
            if percent is None:
                # Keep a factual text-only reading; do not draw a fake 0% bar.
                meter["bar"].pack_forget()
            else:
                meter["bar"].pack(fill="x", pady=(1, 0))
            meter["frame"].grid(
                row=index // 2, column=index % 2, sticky="ew",
                padx=(0, 5 if index % 2 == 0 else 0), pady=(0, 1),
            )
            if percent is not None:
                self._draw_printer_meter(meter)

    def _paint_printer_card(self, card: dict, state: str, title: str,
                            detail: str, notices: str, toner: str, footer: str) -> None:
        state_palette = self.theme_manager.status.get(
            state, self.theme_manager.status["unknown"]
        )
        palette = self.theme_manager.palette
        frame = card["frame"]
        frame.configure(
            bg=state_palette["bg"],
            highlightbackground=state_palette["border"],
            highlightcolor=state_palette["border"],
        )
        for key in ("header", "name", "dot", "ip", "state", "detail", "notices", "toner", "meter_frame", "footer"):
            widget = card[key]
            widget.configure(bg=state_palette["bg"])
        card["name"].configure(fg=state_palette["title"])
        card["dot"].configure(fg=state_palette["dot"])
        card["ip"].configure(fg=palette["muted"])
        card["state"].configure(text=title, fg=state_palette["text"])
        card["detail"].configure(text=detail, fg=state_palette["text"])
        card["notices"].configure(text=notices, fg=palette["accent"])
        card["toner"].configure(text=toner, fg=state_palette["text"])
        if toner:
            if not card["toner"].winfo_manager():
                before = _packed_sibling(card, "meter_frame", "footer")
                card["toner"].pack(fill="x", pady=(3, 0), before=before)
        else:
            card["toner"].pack_forget()
        card["footer"].configure(text=footer, fg=palette["muted"])

    def _rebuild_printer_cards(self) -> None:
        if not hasattr(self, "printer_grid"):
            return
        for child in self.printer_grid.winfo_children():
            child.destroy()
        self.printer_cards = {}

        # The monitor represents only printers that participate in Round Robin.
        # Inactive devices remain available on the Printers tab for later re-enable.
        active_printers = [printer for printer in self.config.printers if printer.enabled]
        active_count = len(active_printers)
        columns = min(5, active_count) if active_count else 1
        rows = (active_count + columns - 1) // columns if active_count else 0
        self.printer_grid_columns = columns

        for col in range(5):
            self.printer_grid.grid_columnconfigure(col, weight=1 if col < columns else 0,
                                                   uniform="printer-card" if col < columns else "")
        for row in range(max(2, self.printer_grid_rows, rows)):
            self.printer_grid.grid_rowconfigure(row, weight=1 if row < rows else 0,
                                                uniform="printer-row" if row < rows else "")
        self.printer_grid_rows = rows

        if hasattr(self, "printer_box"):
            total = len(self.config.printers)
            self.printer_box.configure(
                text=f"Состояние физических принтеров  •  участвуют: {active_count} из {total}"
            )

        if not active_printers:
            ttk.Label(
                self.printer_grid,
                text="Нет принтеров, участвующих в распределении.\\n"
                     "Включите устройства на вкладке «Принтеры».",
                style="Muted.TLabel",
                justify="center",
            ).grid(row=0, column=0, sticky="nsew", padx=12, pady=20)
        else:
            for index, printer in enumerate(active_printers):
                self._create_printer_card(printer, index)

        active_hosts = {printer.host for printer in active_printers}
        latest_rows = getattr(self, "_latest_printer_rows", {})
        self._latest_printer_rows = {
            host: row for host, row in latest_rows.items() if host in active_hosts
        }
        self._update_printer_status(list(self._latest_printer_rows.values()))

    def _update_theme_button(self) -> None:
        if hasattr(self, "theme_button"):
            self.theme_button.configure(
                text="☾ Ночная тема" if self.theme_manager.current == "light" else "☀ Дневная тема"
            )

    def toggle_theme(self) -> None:
        self.config.theme = "dark" if self.theme_manager.current == "light" else "light"
        self.theme_manager.apply(self.config.theme)
        self._update_theme_button()
        self._apply_dashboard_theme()
        try:
            self.store.save(self.config)
            self.footer_var.set(f"Тема сохранена: {'ночная' if self.config.theme == 'dark' else 'дневная'}")
        except Exception as exc:
            self.logger.error("Не удалось сохранить тему: %s", exc)

    def _apply_dashboard_theme(self) -> None:
        palette = self.theme_manager.palette
        if hasattr(self, "printer_grid"):
            self.printer_grid.configure(bg=palette["panel"])
        for key, item, dot in getattr(self, "_legend_widgets", []):
            item.configure(bg=palette["panel"])
            dot.configure(bg=palette["panel"], fg=self.theme_manager.status[key]["dot"])
        for host, card in self.printer_cards.items():
            row = getattr(self, "_latest_printer_rows", {}).get(host)
            if row:
                self._render_printer_card(card, row)
            else:
                self._paint_printer_card(card, "unknown", "ОЖИДАНИЕ", "Нет свежих данных",
                                         "", "", "SNMP: —")
                if isinstance(card, dict) and "meter_frame" in card:
                    self._update_printer_meters(
                        card, [], self.theme_manager.status["unknown"]["bg"],
                        self.theme_manager.status["unknown"]["text"],
                    )
        for tree_name in ("job_tree", "printer_config_tree"):
            tree = getattr(self, tree_name, None)
            if tree is not None:
                tree.tag_configure("ok", foreground=self.theme_manager.status["ready"]["text"])
                tree.tag_configure("busy", foreground=self.theme_manager.status["warning"]["text"])
                tree.tag_configure("error", foreground=self.theme_manager.status["error"]["text"])
        if hasattr(self, "engine_badge"):
            if self.engine_starting:
                color = self.theme_manager.status["warning"]["text"]
                self.engine_badge.configure(foreground=color)
            else:
                self._set_engine_state(bool(self.engine and self.engine.running))

    def show_printer_details(self, host: str) -> None:
        row = getattr(self, "_latest_printer_rows", {}).get(host, {})
        config = next((p for p in self.config.printers if p.host == host), None)
        device = row.get("device_status") or {}
        web = row.get("web_status") or {}
        hardware_alerts, notices = _partition_printer_messages(
            list(device.get("errors") or []) + list(web.get("errors") or []),
            list(device.get("notices") or []) + list(web.get("notices") or []),
        )
        lines = [
            f"Принтер: {config.name if config else host}",
            f"Адрес: {host}:{config.port if config else 9100}",
            f"Состояние TCP: {row.get('status', 'Нет данных')}",
            f"Состояние SNMP: {'доступен' if row.get('snmp_available') else 'нет ответа' if row.get('snmp_available') is False else 'не опрошен'}",
            f"Состояние WSD: {'доступен (порт ' + str(web.get('wsd_port')) + ')' if web.get('wsd_available') is True else 'нет ответа' if web.get('wsd_available') is False else 'не опрошен'}",
        ]
        if row.get("current_job"):
            lines.append(f"Текущее задание: {row['current_job']}")
        if device:
            lines.append(f"Состояние устройства: {device.get('state_text', device.get('state', 'неизвестно'))}")
            if device.get("status_message"):
                lines.append(f"Сообщение на дисплее: {device['status_message']}")
            if device.get("serial_number"):
                lines.append(f"Серийный номер: {device['serial_number']}")
            if device.get("snmp_version_used"):
                lines.append(f"SNMP: v{device['snmp_version_used']}")
            if device.get("identity_oid"):
                lines.append(f"OID идентификации: {device['identity_oid']}")
            if device.get("stale"):
                lines.append("ВНИМАНИЕ: это последнее сохранённое состояние; текущий опрос SNMP не отвечает.")
            lines.append(f"SNMP-имя: {device.get('name', '—')}")
            lines.append(f"Последний опрос: {time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(device.get('polled_at', time.time())))}")
            supply_data = [] if device.get("stale") else (device.get("supplies") or [])
            if not supply_data and not web.get("stale"):
                supply_data = web.get("supplies") or []
            supply_lines = [
                _format_supply_line(item) for item in supply_data
            ]
            supply_lines = [line for line in supply_lines if line]
            if supply_lines:
                lines.extend(["", "РАСХОДНЫЕ МАТЕРИАЛЫ:"])
                lines.extend(f" • {line}" for line in supply_lines)

            tray_data = [] if device.get("stale") else (device.get("trays") or [])
            tray_lines = [
                _format_tray_line(item) for item in tray_data
            ]
            tray_lines = [line for line in tray_lines if line]
            if tray_lines:
                lines.extend(["", "ЗАГРУЗКА ЛОТКОВ:"])
                lines.extend(f" • {line}" for line in tray_lines)
        elif row.get("snmp_error"):
            lines.extend(["", "Ошибка SNMP:", row["snmp_error"]])
        if device or web:
            lines.extend(["", "АППАРАТНЫЕ ПРЕДУПРЕЖДЕНИЯ:"])
            lines.extend(f" • {item.get('text', '')}" for item in hardware_alerts)
            if not hardware_alerts:
                lines.append(" • Нет активных предупреждений")
            lines.extend(["", "ИНФОРМАЦИОННЫЕ СООБЩЕНИЯ:"])
            lines.extend(f" • {item.get('text', '')}" for item in notices)
            if not notices:
                lines.append(" • Нет информационных сообщений")
        lines.extend(["", f"Передано заданий: {row.get('jobs_sent', 0)}"])
        messagebox.showinfo("Подробное состояние принтера", "\n".join(lines), parent=self.root)


    def _update_job_event(self, event: dict):
        if event.get("type") in ("job", "job_progress") and event.get("job"):
            self._upsert_job(event["job"])
        elif event.get("type") == "job_done":
            self._complete_transfer_visualization(str(event.get("job_id", "")))
            self.logger.info(
                "Задание %s передано на %s: %s байт, %.2f с",
                event.get("job_id"), event.get("printer"), event.get("bytes", 0), event.get("elapsed", 0),
            )
        elif event.get("type") == "job_failed":
            self.logger.error(
                "Задание %s требует проверки: %s", event.get("job_id"), event.get("reason")
            )

    def _upsert_job(self, job: dict):
        job_id = job.get("job_id", "")
        if not job_id:
            return
        size = int(job.get("size", 0))
        sent = int(job.get("bytes_sent", 0))
        status = job.get("status", "")
        size_label = f"{size / 1024:.1f} КБ" if size < 1024 * 1024 else f"{size / 1048576:.2f} МБ"
        received = time.strftime("%d.%m %H:%M:%S", time.localtime(job.get("received_at", time.time())))
        detail = (
            f"Отправлено {sent / 1024:.1f} КБ из {size_label}"
            if status == "Печатается" else job.get("error", "")
        )
        page_count = job.get("page_count")
        pages_label = str(page_count) if page_count is not None else "—"
        values = (
            job_id, status, size_label, pages_label,
            job.get("printer", "") or "—", received, detail,
        )
        tag = "ok" if status == "Передано" else "busy" if status == "Печатается" or status.startswith("В очереди") else "error"
        if self.job_tree.exists(job_id):
            self.job_tree.item(job_id, values=values, tags=(tag,))
        else:
            # Новые задания показываем сверху, чтобы текущая печать была видна без прокрутки.
            self.job_tree.insert("", 0, iid=job_id, values=values, tags=(tag,))
        self._update_transfer_visualization(job)
        children = self.job_tree.get_children()
        # Жёсткий лимит строк защищает Tkinter Treeview от разрастания и подвисаний.
        if len(children) > 100:
            for item in children[100:]:
                self.job_tree.delete(item)

    def _update_transfer_visualization(self, job: dict) -> None:
        job_id = str(job.get("job_id", ""))
        if not job_id:
            return
        status = str(job.get("status", ""))
        if status != "Печатается":
            existing = self.transfer_rows.get(job_id)
            if existing and existing.get("completed") and status == "Передано":
                return
            self._remove_transfer_row(job_id)
            return

        row = self.transfer_rows.get(job_id)
        if row is None:
            frame = ttk.Frame(self.transfer_box)
            title = ttk.Label(
                frame, anchor="w", justify="left", wraplength=1100,
            )
            title.pack(fill="x", pady=(0, 2))
            progress_line = ttk.Frame(frame)
            progress_line.pack(fill="x")
            progress = ttk.Progressbar(
                progress_line, mode="determinate", maximum=100, length=260,
            )
            progress.pack(side="left", fill="x", expand=True, padx=(0, 8))
            value = ttk.Label(progress_line, width=34, anchor="e")
            value.pack(side="right")
            row = {
                "frame": frame, "title": title, "progress": progress, "value": value,
            }
            self.transfer_rows[job_id] = row
            self._layout_transfer_rows()

        size = max(0, int(job.get("size", 0)))
        sent = max(0, int(job.get("bytes_sent", 0)))
        percent = min(100.0, sent * 100.0 / size) if size else 0.0
        filename = str(job.get("filename") or job_id)
        printer = str(job.get("printer") or "принтер не выбран")
        row["title"].configure(text=f"{filename}  →  {printer}")
        row["progress"].configure(value=percent)
        row["value"].configure(
            text=f"{percent:.1f}%  •  {sent / 1048576:.2f} / {size / 1048576:.2f} МБ"
        )

    def _remove_transfer_row(self, job_id: str) -> None:
        row = self.transfer_rows.pop(job_id, None)
        if row:
            row["frame"].destroy()
        self._layout_transfer_rows()

    def _layout_transfer_rows(self) -> None:
        # Панель имеет постоянную высоту: изменение числа заданий не сдвигает таблицу.
        rows = list(self.transfer_rows.values())
        for index, row in enumerate(rows[:2]):
            row["frame"].pack(fill="x", pady=1)
        for row in rows[2:]:
            row["frame"].pack_forget()
        if rows:
            self.transfer_empty.pack_forget()
        else:
            self.transfer_empty.pack(fill="x", pady=3)
        hidden = max(0, len(rows) - 2)
        self.transfer_overflow.configure(
            text=f"И ещё передач: {hidden}" if hidden else ""
        )

    def _complete_transfer_visualization(self, job_id: str) -> None:
        row = self.transfer_rows.get(job_id)
        if row is None:
            return
        row["completed"] = True
        row["progress"].configure(value=100)
        row["value"].configure(text="Передано • 100%")
        # Короткая фиксация завершения не меняет геометрию панели или таблицы.
        self.root.after(1200, lambda key=job_id, expected=row: (
            self._remove_transfer_row(key)
            if self.transfer_rows.get(key) is expected else None
        ))

    def _show_queue_info(self, info: dict | None):
        if not info:
            self.queue_info_var.set(f"Очередь «{self.config.queue_name}» не найдена.")
            return
        shared = str(info.get("Shared", "")).strip().casefold() in ("true", "1", "yes")
        if shared:
            server = self.config.share_server or socket.gethostname()
            share_text = f"Сетевой ресурс: \\\\{server}\\{info.get('ShareName', '')}"
        else:
            share_text = "Сетевой ресурс: не опубликован"
        self.queue_info_var.set(
            f"Имя: {info.get('Name', '')}\n"
            f"Драйвер: {info.get('DriverName', '')}\n"
            f"Порт: {info.get('PortName', '')}\n"
            f"Состояние Windows: {info.get('PrinterStatus', '—')}\n"
            f"{share_text}"
        )

    def _poll_logs(self):
        try:
            while True:
                line = self.log_events.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", line + "\n")
                self.log_text.see("end")
                lines = int(self.log_text.index("end-1c").split(".")[0])
                if lines > 1500:
                    self.log_text.delete("1.0", f"{lines - 1200}.0")
                self.log_text.configure(state="disabled")
                self.log_events.task_done()
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(300, self._poll_logs)

    def _clear_log_view(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def open_log_file(self):
        path = app_data_dir() / "print_round_robin.log"
        try:
            os.startfile(str(path))
        except Exception as exc:
            messagebox.showerror("Журнал", f"Не удалось открыть {path}:\n{exc}", parent=self.root)

    def _on_close(self):
        if self.engine and self.engine.running:
            if not messagebox.askyesno(
                "Выход",
                "Ретранслятор работает. При выходе он будет остановлен. Принятые, но ещё не отправленные "
                "задания останутся в локальной очереди и будут восстановлены при следующем запуске. Выйти?",
                parent=self.root,
            ):
                return
            self.engine.stop(wait_seconds=1.0)
        self.save_settings(silent=True)
        self._closing = True
        self.root.destroy()
