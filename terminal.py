"""Full-screen terminal modes for Elyx.

This module is deliberately independent of ide_main.py. The IDE instance is
injected at construction time so terminal.py can use the current workspace,
program runner, output buffer, and theme without creating circular imports.
"""

import ast
import builtins
import codeop
import ctypes
import os
import queue
import shlex
import shutil
import signal
import subprocess
import threading
import traceback

from kivy.clock import Clock
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle
from kivy.metrics import dp, sp
from kivy.resources import resource_find
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivy.utils import get_color_from_hex, platform

from themes import get_theme


MONO_FONT = resource_find("data/fonts/RobotoMono-Regular.ttf") or "Roboto"
MAX_TERMINAL_CHARS = 30000
_PYTHON_STOP = object()


class TerminalScreen(BoxLayout):
    """Full-screen Shell, Python REPL, and Program Console UI."""

    MODES = ("Shell", "Python", "Program")

    def __init__(self, app, on_back, **kwargs):
        super().__init__(orientation="vertical", spacing=0, **kwargs)
        self.app = app
        self.on_back_callback = on_back
        self.theme_name = getattr(app, "theme_name", "Elyx Dark")
        self.palette = get_theme(self.theme_name)["colors"]
        self.colors = {key: get_color_from_hex(value)
                       for key, value in self.palette.items()}
        self.mode = "Shell"
        self._outputs = {name: "" for name in self.MODES}
        self._process = None
        self._shell_busy = False
        self._shell_cwd = os.path.abspath(app.workspace)
        self._shell_history = []
        self._python_namespace = self._make_python_namespace()
        self._python_pending = ""
        self._python_worker = None
        self._python_input_queue = queue.Queue()
        self._python_waiting_input = False
        app_input_panel = getattr(app, "input_panel", None)
        self._program_input_waiting = bool(
            getattr(app, "worker", None) is not None and
            app_input_panel is not None and getattr(app_input_panel, "height", 0) > 0
        )
        self._closed = False
        self._poll_event = None

        with self.canvas.before:
            Color(*self.colors["bg"])
            self._background = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync_background, size=self._sync_background)
        self._build_ui()
        # Attach directly to an already-running program when the terminal opens.
        self.switch_mode("Program" if getattr(app, "worker", None) is not None
                         else "Shell")
        self._poll_event = Clock.schedule_interval(
            self._poll_program_output, 0.2)

    # ------------------------------------------------------------------
    # Theme and basic UI
    # ------------------------------------------------------------------
    def _sync_background(self, *_args):
        self._background.pos = self.pos
        self._background.size = self.size

    def _color(self, name):
        return self.colors.get(name, self.colors["text"])

    def _button(self, text, callback, role="button", height=42,
                width=None, font_size=12):
        button = Button(
            text=text,
            size_hint=(None, None) if width is not None else (1, None),
            height=dp(height),
            width=width if width is not None else 0,
            background_normal="",
            background_down="",
            background_color=self._color(role),
            color=self._color("text"),
            font_size=sp(font_size),
            bold=True,
        )
        button.bind(on_release=callback)
        return button

    def _build_ui(self):
        header = BoxLayout(
            orientation="horizontal", size_hint_y=None, height=dp(54),
            padding=[dp(8), dp(5)], spacing=dp(8),
        )
        self._paint(header, "bar")
        back = self._button("‹  BACK", self._go_back, role="button",
                            width=dp(82), height=42)
        header.add_widget(back)
        title = BoxLayout(orientation="vertical", spacing=0)
        title.add_widget(self._label("ELYX TERMINAL", 13, "text", True))
        title.add_widget(self._label("Full-screen workspace", 9, "muted"))
        header.add_widget(title)
        header.add_widget(Widget())
        self.clear_button = self._button(
            "CLEAR", self.clear_current_output, role="bar",
            width=dp(64), height=38, font_size=10)
        header.add_widget(self.clear_button)
        self.add_widget(header)

        mode_bar = BoxLayout(
            orientation="horizontal", size_hint_y=None, height=dp(46),
            padding=[dp(8), dp(5)], spacing=dp(5),
        )
        self._paint(mode_bar, "bar")
        self.mode_buttons = {}
        for name in self.MODES:
            button = self._button(name, lambda _button, value=name:
                                   self.switch_mode(value),
                                   role="button", height=34, font_size=11)
            self.mode_buttons[name] = button
            mode_bar.add_widget(button)
        self.add_widget(mode_bar)
        self.add_widget(self._divider())

        self.mode_description = self._label(
            "Android shell · current directory is your Elyx workspace",
            10, "muted")
        description_row = BoxLayout(
            size_hint_y=None, height=dp(30), padding=[dp(12), 0])
        description_row.add_widget(self.mode_description)
        self.add_widget(description_row)

        self.scroll = ScrollView(
            do_scroll_x=False, do_scroll_y=True,
            bar_width=dp(3), scroll_type=["bars", "content"],
        )
        self.output_label = Label(
            text="", size_hint_y=None, halign="left", valign="top",
            font_name=MONO_FONT, font_size=sp(12),
            color=self._color("output"), padding=[dp(12), dp(10)],
        )
        self.output_label.bind(
            width=self._update_output_width,
            texture_size=self._update_output_height,
        )
        self.scroll.add_widget(self.output_label)
        self.add_widget(self.scroll)

        self.action_row = BoxLayout(
            orientation="horizontal", size_hint_y=None, height=dp(48),
            padding=[dp(8), dp(4)], spacing=dp(6),
        )
        self.run_button = self._button(
            "RUN CURRENT FILE", self.run_current_file, role="run", height=38)
        self.stop_button = self._button(
            "STOP", self.stop_current, role="stop", height=38)
        self.stop_button.disabled = True
        self.action_row.add_widget(self.run_button)
        self.action_row.add_widget(self.stop_button)
        self.add_widget(self.action_row)

        input_row = BoxLayout(
            orientation="horizontal", size_hint_y=None, height=dp(58),
            padding=[dp(8), dp(7)], spacing=dp(7),
        )
        self._paint(input_row, "bar")
        self.prompt_label = self._label("$", 15, "accent", True)
        self.prompt_label.size_hint_x = None
        self.prompt_label.width = dp(24)
        input_row.add_widget(self.prompt_label)
        self.command_input = TextInput(
            text="", hint_text="Enter a shell command",
            multiline=False, write_tab=False, font_size=sp(14),
            text_validate_unfocus=False,  # keep the keyboard open
            foreground_color=self._color("text"),
            hint_text_color=self._color("muted"),
            cursor_color=self._color("accent"),
            background_normal="", background_active="",
            background_color=self._color("bg"), padding=[dp(9), dp(11)],
        )
        self.command_input.bind(on_text_validate=self.submit)
        input_row.add_widget(self.command_input)
        self.send_button = self._button(
            "SEND", self.submit, role="primary", width=dp(62),
            height=40, font_size=10)
        input_row.add_widget(self.send_button)
        self.add_widget(input_row)

        self.status_label = self._label("Ready", 9, "muted")
        status = BoxLayout(
            size_hint_y=None, height=dp(22), padding=[dp(10), 0])
        self._paint(status, "bar")
        status.add_widget(self.status_label)
        self.add_widget(status)

    def _paint(self, widget, role):
        with widget.canvas.before:
            Color(*self._color(role))
            rect = Rectangle(pos=widget.pos, size=widget.size)
        widget.bind(pos=lambda w, value: setattr(rect, "pos", value),
                    size=lambda w, value: setattr(rect, "size", value))

    def _label(self, text, size, role, bold=False):
        label = Label(
            text=text, font_size=sp(size), color=self._color(role),
            bold=bold, halign="left", valign="middle",
        )
        label.bind(size=lambda widget, value: setattr(
            widget, "text_size", value))
        return label

    def _divider(self):
        line = Widget(size_hint_y=None, height=dp(1))
        self._paint(line, "border")
        return line

    def _update_output_width(self, _label, width):
        self.output_label.text_size = (max(0, width - dp(24)), None)

    def _update_output_height(self, _label, size):
        self.output_label.height = max(size[1] + dp(20), dp(42))
        Clock.schedule_once(self._scroll_to_bottom, 0.04)

    def _scroll_to_bottom(self, _dt):
        self.scroll.scroll_y = 0

    # ------------------------------------------------------------------
    # Output and modes
    # ------------------------------------------------------------------
    def _write(self, text, mode=None):
        """Append output safely, including calls from worker threads."""
        target_mode = mode or self.mode
        Clock.schedule_once(
            lambda _dt, value=str(text), target=target_mode:
            self._append_ui(value, target), 0)

    def _append_ui(self, text, mode):
        if self._closed or mode == "Program":
            return
        self._outputs[mode] += text
        self._outputs[mode] = self._outputs[mode][-MAX_TERMINAL_CHARS:]
        if self.mode == mode:
            self.output_label.text = self._outputs[mode]

    def _replace_output(self, text):
        self.output_label.text = text or ""

    def switch_mode(self, name):
        if name not in self.MODES:
            return
        self.mode = name
        for mode, button in self.mode_buttons.items():
            button.background_color = self._color(
                "accent" if mode == name else "button")
            button.color = self._color("bg" if mode == name else "text")

        self.run_button.disabled = (name != "Program")
        self.run_button.opacity = 1 if name == "Program" else 0
        self.run_button.size_hint_x = 1 if name == "Program" else 0
        self.run_button.width = 0 if name == "Program" else dp(1)
        self.stop_button.text = {
            "Shell": "STOP SHELL COMMAND",
            "Python": "INTERRUPT PYTHON",
            "Program": "STOP PROGRAM",
        }[name]
        self.stop_button.disabled = True
        self.action_row.opacity = 1
        self.action_row.height = dp(48)
        self.action_row.disabled = False
        self.command_input.text = ""
        input_waiting = (self._program_input_waiting or
                         self._python_waiting_input)
        self.command_input.disabled = name == "Program" and not input_waiting
        self.send_button.disabled = name == "Program" and not input_waiting
        if self._program_input_waiting or self._python_waiting_input:
            self.prompt_label.text = "IN"
        else:
            self.prompt_label.text = {
                "Shell": "$",
                "Python": "..." if self._python_pending else ">>>",
                "Program": "IN",
            }[name]
        self.mode_description.text = {
            "Shell": "Android/Linux shell · starts in your Elyx workspace",
            "Python": "Interactive Python session · variables persist between commands",
            "Program": "Run the active editor file and interact with its input() prompts",
        }[name]
        if self._program_input_waiting:
            self.command_input.hint_text = "Program is waiting for input()"
        elif self._python_waiting_input:
            self.command_input.hint_text = "Enter input() response"
        else:
            self.command_input.hint_text = {
                "Shell": "Enter a shell command",
                "Python": "Enter Python code (one line at a time)",
                "Program": "Run a file to interact with input()",
            }[name]
        if name == "Python" and self._python_waiting_input:
            self.command_input.disabled = False
            self.send_button.disabled = False
        self._refresh_program_controls()
        if name == "Program":
            self._replace_output(self.app.output_label.text)
            self.status_label.text = "Program Console · output is shared with the IDE"
            self._refresh_program_controls()
        else:
            self.output_label.text = self._outputs[name]
            self.status_label.text = (
                "Shell: " + self._display_cwd() if name == "Shell"
                else "Python REPL · session remains active while switching modes")
            self.command_input.disabled = False
            self.send_button.disabled = False
        Clock.schedule_once(self._focus_input, 0.1)

    def _focus_input(self, _dt):
        if not self._closed and self.mode != "Program":
            self.command_input.focus = True

    def clear_current_output(self, *_args):
        if self.mode == "Program":
            self.app.clear_output()
            self._replace_output("")
        else:
            self._outputs[self.mode] = ""
            self.output_label.text = ""
        self.status_label.text = "Output cleared"

    def submit(self, *_args):
        value = self.command_input.text
        if self._program_input_waiting:
            self.submit_program_input(value)
            return
        if self._python_waiting_input:
            self.command_input.text = ""
            self.submit_python_line(value)
            return
        # A blank line must get through to finish a Python block.
        if not value.strip() and not (
                self.mode == "Python" and self._python_pending):
            return
        self.command_input.text = ""
        if self.mode == "Shell":
            self.run_shell_command(value)
        elif self.mode == "Python":
            self.submit_python_line(value)

    # ------------------------------------------------------------------
    # Shell mode
    # ------------------------------------------------------------------
    def _display_cwd(self):
        try:
            relative = os.path.relpath(self._shell_cwd, self.app.workspace)
            return "~" if relative == "." else "~/" + relative
        except (ValueError, OSError):
            return self._shell_cwd

    def run_shell_command(self, command):
        if self._shell_busy:
            self._write("[A shell command is already running]\n", "Shell")
            return
        command = command.strip()
        if not command:
            return
        self._shell_history.append(command)
        self._write("%s $ %s\n" % (self._display_cwd(), command), "Shell")

        try:
            parts = shlex.split(command)
        except ValueError as exc:
            self._write("Shell parse error: %s\n" % exc, "Shell")
            return
        if not parts:
            return

        name = parts[0]
        if name == "clear":
            self._outputs["Shell"] = ""
            self.output_label.text = ""
            return
        if name == "help":
            self._write(
                "Built-ins: cd, pwd, clear, help, exit\n"
                "Other commands are passed to Android's /system/bin/sh.\n",
                "Shell")
            return
        if name == "exit":
            self._go_back()
            return
        if name == "pwd":
            self._write(self._shell_cwd + "\n", "Shell")
            return
        if name == "cd":
            target = parts[1] if len(parts) > 1 else self.app.workspace
            if target == "~":
                target = self.app.workspace
            elif target.startswith("~/"):
                target = os.path.join(self.app.workspace, target[2:])
            elif not os.path.isabs(target):
                target = os.path.join(self._shell_cwd, target)
            target = os.path.abspath(os.path.expanduser(target))
            if os.path.isdir(target):
                self._shell_cwd = target
                self.status_label.text = "Shell: " + self._display_cwd()
            else:
                self._write("cd: not a directory: %s\n" % parts[1], "Shell")
            return

        shell = ("/system/bin/sh" if platform == "android" and
                 os.path.exists("/system/bin/sh") else
                 (shutil.which("sh") or "/bin/sh"))
        self._shell_busy = True
        self._refresh_program_controls()
        thread = threading.Thread(
            target=self._shell_worker,
            args=(shell, command, self._shell_cwd), daemon=True,
        )
        thread.start()

    def _shell_worker(self, shell, command, cwd):
        try:
            process = subprocess.Popen(
                [shell, "-c", command], cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
                start_new_session=(os.name != "nt"),
            )
            self._process = process
            if process.stdout is not None:
                for line in iter(process.stdout.readline, ""):
                    self._write(line, "Shell")
            return_code = process.wait()
            if return_code:
                self._write("[process exited with code %d]\n" % return_code,
                            "Shell")
        except Exception as exc:
            self._write("Shell error: %s: %s\n" % (type(exc).__name__, exc),
                        "Shell")
        finally:
            self._process = None
            self._shell_busy = False
            Clock.schedule_once(self._refresh_program_controls, 0)

    def _stop_shell(self):
        process = self._process
        if process is None:
            return
        try:
            if os.name != "nt" and process.pid:
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        self._write("\n[Shell process stopped]\n", "Shell")

    # ------------------------------------------------------------------
    # Python REPL
    # ------------------------------------------------------------------
    def _make_python_namespace(self):
        custom_builtins = dict(vars(builtins))
        custom_builtins["print"] = self._repl_print
        custom_builtins["input"] = self._repl_input
        return {"__name__": "__main__", "__builtins__": custom_builtins}

    def _repl_print(self, *values, sep=" ", end="\n", **kwargs):
        if "file" in kwargs and kwargs["file"] is not None:
            file = kwargs["file"]
            file.write(sep.join(str(value) for value in values) + end)
            return
        self._write(sep.join(str(value) for value in values) + end, "Python")

    def _repl_input(self, prompt=""):
        if prompt:
            self._write(str(prompt), "Python")
        Clock.schedule_once(self._show_python_input_waiting, 0)
        answer = self._python_input_queue.get()
        if answer is _PYTHON_STOP:
            raise KeyboardInterrupt
        return answer

    def _show_python_input_waiting(self, _dt):
        self._python_waiting_input = True
        self.prompt_label.text = "IN"
        self.command_input.hint_text = "Enter input() response"
        self.command_input.disabled = False
        self.send_button.disabled = False
        self.command_input.focus = True
        self.status_label.text = "Python program is waiting for input()"

    def submit_python_line(self, line):
        if self._python_waiting_input:
            self._python_waiting_input = False
            self._write(line + "\n", "Python")
            self._python_input_queue.put(line)
            self.prompt_label.text = ">>>"
            self.command_input.hint_text = "Enter Python code"
            return
        if self._python_worker is not None and self._python_worker.is_alive():
            self._write("[Python command is still running]\n", "Python")
            return
        if getattr(self.app, "worker", None) is not None:
            self._write("[Stop the editor program before using the Python REPL]\n",
                        "Python")
            return

        prompt = "... " if self._python_pending else ">>> "
        self._write(prompt + line + "\n", "Python")
        if self._python_pending:
            # Keep the final interactive line open until a blank line closes
            # a compound statement, matching the normal Python REPL workflow.
            source = (self._python_pending + line if line else
                      self._python_pending + "\n")
        else:
            source = line
        try:
            compiled = codeop.compile_command(source, "<elyx-repl>", "single")
        except (SyntaxError, OverflowError, ValueError):
            self._write(traceback.format_exc(), "Python")
            self._python_pending = ""
            self.prompt_label.text = ">>>"
            return
        if compiled is None:
            self._python_pending = source + ("\n" if line else "")
            self.prompt_label.text = "..."
            self.status_label.text = "Python REPL · continue the block; send a blank line to run it"
            return

        self._python_pending = ""
        self.status_label.text = "Executing Python..."
        worker = threading.Thread(
            target=self._execute_python_repl, args=(source,), daemon=True)
        self._python_worker = worker
        worker.start()

    def _execute_python_repl(self, source):
        previous_cwd = os.getcwd()
        previous_sys_path = list(__import__("sys").path)
        try:
            os.chdir(self.app.workspace)
            if self.app.workspace not in __import__("sys").path:
                __import__("sys").path.insert(0, self.app.workspace)
            tree = ast.parse(source, filename="<elyx-repl>")
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last_expression = tree.body.pop()
                if tree.body:
                    statements = ast.Module(body=tree.body, type_ignores=[])
                    exec(compile(statements, "<elyx-repl>", "exec"),
                         self._python_namespace)
                expression = ast.Expression(body=last_expression.value)
                value = eval(compile(expression, "<elyx-repl>", "eval"),
                             self._python_namespace)
                if value is not None:
                    self._write(repr(value) + "\n", "Python")
            else:
                exec(compile(tree, "<elyx-repl>", "exec"),
                     self._python_namespace)
        except KeyboardInterrupt:
            self._write("\nKeyboardInterrupt\n", "Python")
        except BaseException:
            self._write(traceback.format_exc(), "Python")
        finally:
            try:
                os.chdir(previous_cwd)
            except OSError:
                pass
            import sys
            sys.path[:] = previous_sys_path
            self._python_worker = None
            Clock.schedule_once(self._python_command_finished, 0)

    def _python_command_finished(self, _dt):
        if self._closed:
            return
        if not self._python_waiting_input:
            self.prompt_label.text = ">>>"
            self.command_input.hint_text = "Enter Python code"
            self.status_label.text = "Python REPL · session ready"
        self._refresh_program_controls()

    def _interrupt_python(self):
        thread = self._python_worker
        if thread is None or thread.ident is None or not thread.is_alive():
            return
        try:
            result = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(thread.ident), ctypes.py_object(KeyboardInterrupt))
            if result > 1:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(
                    ctypes.c_ulong(thread.ident), None)
        except Exception as exc:
            self._write("Could not interrupt Python: %s\n" % exc, "Python")

    # ------------------------------------------------------------------
    # Program Console mode (reuses the IDE's existing execution pipeline)
    # ------------------------------------------------------------------
    def run_current_file(self, *_args):
        if self.mode != "Program":
            return
        if self.app.worker is not None:
            self.status_label.text = "A program is already running"
            return
        self.app.run_code(None)
        self._replace_output(self.app.output_label.text)
        self._refresh_program_controls()

    def stop_current(self, *_args):
        if self.mode == "Program":
            if self.app.worker is not None:
                self.app.stop_code(None)
        elif self.mode == "Shell":
            self._stop_shell()
        elif self.mode == "Python":
            self._interrupt_python()

    def set_program_input_waiting(self):
        self._program_input_waiting = True
        self.prompt_label.text = "IN"
        self.command_input.disabled = False
        self.send_button.disabled = False
        self.command_input.hint_text = "Program is waiting for input()"
        self.command_input.focus = True
        self.status_label.text = "Program waiting for input() · enter a response"

    def hide_program_input(self):
        self._program_input_waiting = False
        self.command_input.text = ""
        if self.mode == "Program":
            waiting_for_python = self._python_waiting_input
            self.command_input.disabled = not waiting_for_python
            self.send_button.disabled = not waiting_for_python
            self.command_input.hint_text = (
                "Enter input() response" if waiting_for_python
                else "Run a file to interact with input()")
            self.prompt_label.text = "IN"
        elif self.mode == "Shell":
            self.command_input.disabled = False
            self.send_button.disabled = False
            self.command_input.hint_text = "Enter a shell command"
            self.prompt_label.text = "$"
        elif self.mode == "Python":
            self.command_input.disabled = False
            self.send_button.disabled = False
            self.command_input.hint_text = (
                "Enter input() response" if self._python_waiting_input
                else "Enter Python code (one line at a time)")
            self.prompt_label.text = (
                "IN" if self._python_waiting_input else ">>>")

    def submit_program_input(self, value=None):
        if not self._program_input_waiting:
            return
        answer = self.command_input.text if value is None else value
        self.hide_program_input()
        self.app.append_output(str(answer) + "\n")
        self.app.input_queue.put(answer)
        self.status_label.text = "Program running..."

    def _poll_program_output(self, _dt):
        if self._closed:
            return
        if (self._program_input_waiting and
                getattr(self.app, "worker", None) is None):
            self.hide_program_input()
        if (self._program_input_waiting and
                getattr(self.app, "worker", None) is None):
            self.hide_program_input()
        if self.mode == "Program":
            text = getattr(self.app.output_label, "text", "")
            if text != self.output_label.text:
                self._replace_output(text)
        self._refresh_program_controls()

    def _refresh_program_controls(self, _dt=None):
        if self._closed:
            return
        if self.mode == "Program":
            running = getattr(self.app, "worker", None) is not None
            if not running and self._program_input_waiting:
                self.hide_program_input()
            self.stop_button.disabled = not running
            self.run_button.disabled = running
            if running and not self._program_input_waiting:
                self.status_label.text = "Program running..."
            elif not running and not self._program_input_waiting:
                self.status_label.text = "Program Console · ready"
        elif self.mode == "Shell":
            self.stop_button.disabled = not self._shell_busy
        elif self.mode == "Python":
            running = (self._python_worker is not None and
                       self._python_worker.is_alive())
            self.stop_button.disabled = not running

    # ------------------------------------------------------------------
    # Navigation and lifecycle
    # ------------------------------------------------------------------
    def _go_back(self, *_args):
        if self.on_back_callback is not None:
            self.on_back_callback()

    def on_leave(self):
        self._closed = True
        if self._poll_event is not None:
            self._poll_event.cancel()
            self._poll_event = None
        if self._process is not None:
            self._stop_shell()
        # Wake a REPL thread blocked inside input() before interrupting it.
        self._python_input_queue.put(_PYTHON_STOP)
        self._interrupt_python()
