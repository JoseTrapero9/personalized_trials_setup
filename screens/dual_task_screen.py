"""Dual-task split screen: game (left) + battery assembly (right)."""

import csv
import os
import time

from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtGui import QFont, QPixmap
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from audio import audio_sys
from config import (
    BATTERY_CUE_CONDITIONS,
    DELIVERY_WINDOW_SECONDS,
    HANDOVER_FEEDBACK,
    HANDOVER_FEEDBACK_WAIT_SECONDS,
    WRONG_POINT_FEEDBACK,
    correct_audio,
    error_cue_audio,
    LOG_TRAINING_CSV,
    MAX_ROUNDS_PER_CONDITION,
    RETRIEVAL_SECONDS,
    TASK_SECONDS_DEFAULT,
    TRAINING_RADIO_OFFSET,
    WARMUP_RADIO_PROBLEMS,
    USE_RADIO_CONTAINER_CUES,
    WARNING_SECONDS,
    alarm_audio,
    assembly_seconds,
    base_dir,
    container1_audio,
    container2_audio,
    incorrect_audio
)
import leaderboard
from game import RadioPanelGame
from feedback_cues import channels_for, play_feedback
from haptics import play_pickup_cue
from lsl_markers import send_marker
from sequences import load_condition_sequence
from state import state
from texts import t
from ui_helpers import auto_fit_label, make_training_tag


class DualTaskScreen(QWidget):
    def __init__(self, round_complete_cb, condition_complete_cb, get_scenario_cb):
        super().__init__()
        self.round_complete_cb = round_complete_cb
        self.condition_complete_cb = condition_complete_cb
        self.get_scenario_cb = get_scenario_cb

        # State machine: "PLAY_TO_CHECKPOINT" -> "RETRIEVAL_PAUSE" -> "DUAL_ASSEMBLY" -> "DELIVERY_PAUSE"
        self.phase = "PLAY_TO_CHECKPOINT"
        self.current_round = 0
        self.max_rounds = MAX_ROUNDS_PER_CONDITION
        self.container_toggle = True

        self.pause_ticks_left = 0
        self.assembly_ticks_left = TASK_SECONDS_DEFAULT
        self.alarm_triggered = False
        self.active_collection_pt = 1
        self.task_start_time = 0.0
        self.current_task_info = ""
        self.warn_visible = False

        self.evaluated = False
        self.assembly_status = "none"
        self.pending_log = None
        self.session_csv_path = None
        self.sequence = []
        self.sequence_file = ""
        self.feedback_wanted = None       # (round, time of the handover): feedback waits for the verdict
        self.practice_result = None       # (round, is_correct) training result from the camera PC
        self._wrong_point_at = 0.0

        self.phase_timer = QTimer(self)
        self.phase_timer.timeout.connect(self._on_phase_timer_tick)

        self.blink_timer = QTimer(self)
        self.blink_timer.timeout.connect(self._on_blink_tick)

        self.init_ui()

    def init_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(14)

        # LEFT PANEL: plant-radio button game
        self.game_widget = RadioPanelGame()
        self.game_widget.checkpoint_reached.connect(self.start_retrieval_checkpoint)
        main_layout.addWidget(self.game_widget, stretch=6)

        # RIGHT PANEL: Battery Task + Rules
        self.right_container = QFrame()
        self.right_container.setFrameShape(QFrame.StyledPanel)
        self.right_container.setStyleSheet("background-color: white; border-radius: 12px;")
        right_layout = QVBoxLayout(self.right_container)
        right_layout.setContentsMargins(20, 16, 20, 16)
        right_layout.setSpacing(10)

        self.training_tag = make_training_tag()
        right_layout.addWidget(self.training_tag, alignment=Qt.AlignCenter)

        self.round_label = QLabel("ROUND 1 / 8")
        self.round_label.setFont(QFont("Helvetica", 20, QFont.Bold))
        self.round_label.setStyleSheet("color: #475467; letter-spacing: 1px;")
        self.round_label.setAlignment(Qt.AlignCenter)
        right_layout.addWidget(self.round_label)

        # System Failed Banner on the Battery Screen
        self.system_failed_label = QLabel("")
        self.system_failed_label.setFont(QFont("Helvetica", 22, QFont.Bold))
        self.system_failed_label.setAlignment(Qt.AlignCenter)
        self.system_failed_label.setWordWrap(True)
        self.system_failed_label.setStyleSheet(
            "color: white; background-color: #D92D20; border-radius: 10px; padding: 12px;"
        )
        self.system_failed_label.hide()
        right_layout.addWidget(self.system_failed_label)

        self.header_label = QLabel("ADVANCE TO CHECKPOINT")
        self.header_label.setFont(QFont("Helvetica", 22, QFont.Bold))
        self.header_label.setStyleSheet("color: #555;")
        self.header_label.setAlignment(Qt.AlignCenter)
        self.header_label.setWordWrap(True)
        right_layout.addWidget(self.header_label)

        self.timer_label = QLabel("")
        self.timer_label.setFont(QFont("Helvetica", 72, QFont.Bold))
        self.timer_label.setAlignment(Qt.AlignCenter)
        self.timer_label.setStyleSheet("color: #111;")
        right_layout.addWidget(self.timer_label)

        self.warning_label = QLabel("")
        self.warning_label.setFont(QFont("Helvetica", 32, QFont.Bold))
        self.warning_label.setStyleSheet("color: red;")
        self.warning_label.setAlignment(Qt.AlignCenter)
        self.warning_label.setFixedHeight(45)
        right_layout.addWidget(self.warning_label)

        self.image_label = QLabel()
        self.image_label.setAlignment(Qt.AlignCenter)
        self.image_label.hide()
        right_layout.addWidget(self.image_label)

        self.target_sum_label = QLabel("")
        self.target_sum_label.setAlignment(Qt.AlignCenter)
        self.target_sum_label.setStyleSheet("font-weight: bold; color: #222;")
        right_layout.addWidget(self.target_sum_label)

        self.instruction_label = QLabel("")
        self.instruction_label.setAlignment(Qt.AlignCenter)
        self.instruction_label.setStyleSheet("font-weight: bold; color: #0056B3;")
        self.instruction_label.setWordWrap(True)
        right_layout.addWidget(self.instruction_label)

        right_layout.addStretch(1)

        # Rules Box embedded cleanly inside the Right Panel
        rules_box = QFrame()
        rules_box.setStyleSheet("background-color: #F8FAFC; border: 2px solid #E2E8F0; border-radius: 10px;")
        rules_layout = QHBoxLayout(rules_box)
        rules_layout.setContentsMargins(16, 10, 16, 10)

        colors_lbl = QLabel(
            "<b>Colors:</b><br>"
            "<font color='blue'>Blue:</font> 1 &nbsp;&nbsp; <font color='red'>Red:</font> 2<br>"
            "<font color='#B8860B'>Yellow:</font> 3 &nbsp;&nbsp; <font color='green'>Green:</font> 4"
        )
        colors_lbl.setFont(QFont("Helvetica", 18))

        slots_lbl = QLabel(
            "<b>Slots:</b><br>"
            "Slot 1 = ×1<br>"
            "Slot 2 = ×2<br>"
            "Slot 3 = ×3"
        )
        slots_lbl.setFont(QFont("Helvetica", 18))

        rules_layout.addWidget(colors_lbl)
        rules_layout.addWidget(slots_lbl)
        right_layout.addWidget(rules_box)

        self.handover_label = QLabel("")
        self.handover_label.setFont(QFont("Helvetica", 19))
        self.handover_label.setAlignment(Qt.AlignCenter)
        self.handover_label.setWordWrap(True)
        self.handover_label.setStyleSheet(
            "color: #1E293B; padding: 12px; background-color: #E2E8F0; border-radius: 8px;"
        )
        right_layout.addWidget(self.handover_label)

        main_layout.addWidget(self.right_container, stretch=5)
        self.right_container.hide()

    def start_condition_session(self, max_rounds: int):
        self.flush_pending_log()
        self.max_rounds = max_rounds
        self.current_round = 0
        self.container_toggle = True
        self.session_csv_path = None
        if state.training_active and state.training_sequence:
            # log_files/training_<condition>.txt: the camera PC loads the same file and sends the battery cues
            self.sequence, self.sequence_file = state.training_sequence, state.training_sequence_file or "training"
        else:
            self.sequence, self.sequence_file = load_condition_sequence(state.subject_number, state.current_condition)
        send_marker(f"Sequence_File_{self.sequence_file}")
        self.system_failed_label.hide()
        self.system_failed_label.setText(t("system_failed"))
        self.right_container.hide()

        if state.training_active:
            self.training_tag.show()
        else:
            self.training_tag.hide()

        self.handover_label.setText(t("advance"))
        # general leaderboard: the score continues from the participant's other conditions (not in training)
        self.game_widget.score_offset = 0 if state.training_active else \
            leaderboard.carried_score(state.subject_number, state.current_condition)
        # training: every block starts further into the training instructions (the warm-up uses the first ones)
        offset = (WARMUP_RADIO_PROBLEMS + state.training_block * TRAINING_RADIO_OFFSET) if state.training_active else 0
        self.game_widget.start(order_offset=offset)
        self._enter_play_to_checkpoint()
        self.setFocus()

    def _enter_play_to_checkpoint(self):
        self.phase = "PLAY_TO_CHECKPOINT"
        self.phase_timer.stop()
        self.blink_timer.stop()
        self.system_failed_label.hide()
        self.game_widget.set_system_failed(False)
        self.game_widget.set_pause(False)
        self.game_widget.set_counting(True)
        self.game_widget.reset_checkpoint_counter()

        # Keep full focus on the radio game until the checkpoint splits the screen
        self.right_container.hide()

    def start_retrieval_checkpoint(self):
        """Triggered by the game after PROBLEMS_PER_CHECKPOINT radio problems (solved or not)."""
        if self.phase != "PLAY_TO_CHECKPOINT":
            return

        self.current_round += 1
        self.phase = "RETRIEVAL_PAUSE"
        self.pause_ticks_left = RETRIEVAL_SECONDS

        target_container = "I" if self.container_toggle else "II"
        send_marker(f"Checkpoint_Retrieval_Start_Round_{self.current_round}_Container_{target_container}")

        self.game_widget.set_counting(False)
        self.game_widget.set_pause(
            True,
            title=t("checkpoint_title", r=self.current_round, m=self.max_rounds),
            subtitle=t("checkpoint_sub", c=target_container),
            seconds_left=self.pause_ticks_left
        )
        cue = "container_1" if self.container_toggle else "container_2"
        if not (USE_RADIO_CONTAINER_CUES and self.game_widget.announce(cue)):
            audio_sys.play_participant(container1_audio if self.container_toggle else container2_audio)
        if "haptic" in BATTERY_CUE_CONDITIONS.get(self.get_scenario_cb(), ()):
            play_pickup_cue()
        self.container_toggle = not self.container_toggle
        self.phase_timer.start(1000)

    def _start_dual_assembly_phase(self):
        """Splits the screen: battery task on the right while the radio game keeps going."""
        self.phase = "DUAL_ASSEMBLY"
        self.right_container.show()

        self.assembly_ticks_left = assembly_seconds(self.get_scenario_cb())

        self.evaluated = False
        self.assembly_status = "none"
        self.pending_log = None
        self.feedback_wanted = None
        self.practice_result = None
        self.alarm_triggered = False
        self.active_collection_pt = 1 if (self.current_round % 2 != 0) else 2
        self.task_start_time = time.perf_counter()
        self.warn_visible = False

        seq = self.sequence
        idx = (self.current_round - 1) % len(seq)
        mode, p1, p2 = seq[idx]

        self.round_label.setText(t("round", r=self.current_round, m=self.max_rounds))
        self.header_label.setText(t("solve_header"))
        self.system_failed_label.hide()
        self.game_widget.set_system_failed(False)

        if mode == "image":
            self.target_sum_label.hide()
            self.instruction_label.hide()
            self.image_label.show()
            self.current_task_info = f"image_{p1}"
            img_path = os.path.join(base_dir, "workpieces", p1)
            if os.path.exists(img_path):
                pixmap = QPixmap(img_path)
                self.image_label.setPixmap(pixmap.scaledToWidth(260, Qt.SmoothTransformation))
            else:
                self.image_label.setText(f"[Image: {p1}]")
        else:
            self.image_label.clear()
            self.image_label.hide()
            self.target_sum_label.show()
            self.instruction_label.show()
            self.current_task_info = f"sum_{p1}_{p2}"
            auto_fit_label(self.target_sum_label, f"Sum must be {p1}", max_size=34, min_size=22)
            auto_fit_label(self.instruction_label, str(p2), max_size=36, min_size=20)

        self.handover_label.setText(self._deliver_hint())

        self.timer_label.setStyleSheet("color: #111;")
        self.timer_label.setText(f"{self.assembly_ticks_left} s")
        self.warning_label.setText("")
        self.blink_timer.stop()

        send_marker(f"Dual_Workpiece_Task_Started_Round_{self.current_round}_Type_{self.current_task_info}")
        self.game_widget.set_pause(False, start_problem_now=True)
        self.phase_timer.start(1000)

    def trigger_deliver(self):
        """Called when 'D' is pressed during assembly."""
        if self.phase != "DUAL_ASSEMBLY":
            return

        self.phase = "DELIVERY_PAUSE"
        self.pause_ticks_left = DELIVERY_WINDOW_SECONDS

        pt_name, key_hint = self._point_names()

        send_marker(f"Voice_Deliver_Activated_Round_{self.current_round}")
        self.game_widget.set_pause(
            True,
            title=t("delivery_title", s=DELIVERY_WINDOW_SECONDS),
            subtitle=t("delivery_sub", pt=pt_name, key=key_hint),
            seconds_left=self.pause_ticks_left
        )
        self.handover_label.setText(t("delivery_active", s=self.pause_ticks_left, pt=pt_name, key=key_hint))

    def _on_phase_timer_tick(self):
        if self.phase == "RETRIEVAL_PAUSE":
            self.pause_ticks_left -= 1
            if self.pause_ticks_left <= 0:
                self.phase_timer.stop()
                send_marker("Retrieval_Finished")
                self._start_dual_assembly_phase()
            else:
                self.game_widget.set_pause_seconds(self.pause_ticks_left)

        elif self.phase == "DUAL_ASSEMBLY":
            self.assembly_ticks_left -= 1
            self._update_assembly_countdown()

        elif self.phase == "DELIVERY_PAUSE":
            self.pause_ticks_left -= 1
            # Keep assembly timer ticking in the background if not yet at 0
            if self.assembly_ticks_left > 0:
                self.assembly_ticks_left -= 1
                self._update_assembly_countdown()

            if self.pause_ticks_left <= 0:
                # If participant didn't press the button within 5s, resume traffic and let them press "D" again
                send_marker("Delivery_Window_Expired_Resuming_Traffic")
                self.phase = "DUAL_ASSEMBLY"
                self.game_widget.set_pause(False)
                self.handover_label.setText(self._deliver_hint())
            else:
                self.game_widget.set_pause_seconds(self.pause_ticks_left)

    def _update_assembly_countdown(self):
        if 0 < self.assembly_ticks_left <= WARNING_SECONDS:
            self.timer_label.setStyleSheet("color: red;")
            if not self.blink_timer.isActive():
                self.warn_visible = True
                self.warning_label.setText(t("warning_finish"))
                self.blink_timer.start(250)

        if self.assembly_ticks_left <= 0:
            self.timer_label.setText("0 s")
            self.timer_label.setStyleSheet("color: red;")

            if not self.blink_timer.isActive():
                self.warn_visible = True
                self.blink_timer.start(250)

            if not self.alarm_triggered:
                self.alarm_triggered = True
                send_marker("Workpiece_Task_Overtime_System_Failed_Started")
                audio_sys.start_looping_alarm(alarm_audio, volume=0.9)
                self.system_failed_label.show()
                self.game_widget.set_system_failed(True, True)
        else:
            self.timer_label.setText(f"{self.assembly_ticks_left} s")

    def _on_blink_tick(self):
        self.warn_visible = not self.warn_visible
        if self.alarm_triggered:
            self.warning_label.setText(t("failed_short") if self.warn_visible else "")
            self.game_widget.set_system_failed(True, self.warn_visible)
            if self.warn_visible:
                self.system_failed_label.setStyleSheet(
                    "color: white; background-color: #D92D20; border-radius: 10px; padding: 12px;"
                )
            else:
                self.system_failed_label.setStyleSheet(
                    "color: white; background-color: #7F1D1D; border-radius: 10px; padding: 12px;"
                )
        else:
            self.warning_label.setText(t("warning_finish") if self.warn_visible else "")

    def handover_received(self, point_pressed: int):
        """Accepts Left (Point 1) or Right (Point 2) button press during assembly or delivery window."""
        if self.phase not in ["DUAL_ASSEMBLY", "DELIVERY_PAUSE"]:
            return
        if self.active_collection_pt is None:
            return
        if point_pressed != self.active_collection_pt:
            self._wrong_point(point_pressed)
            return

        self.phase_timer.stop()
        self.blink_timer.stop()
        self.warning_label.setText("")
        self.system_failed_label.hide()
        self.game_widget.set_system_failed(False)
        self.game_widget.set_pause(False)

        elapsed = time.perf_counter() - self.task_start_time

        if self.alarm_triggered:
            audio_sys.stop_looping_alarm()
            send_marker("Workpiece_Task_Overtime_System_Failed_Stopped")
        else:
            # Speed bonus for delivering before system failure
            self.game_widget.score += 75

        send_marker(f"Handover_Confirmed_Point_{point_pressed}_Duration_{round(elapsed, 3)}")

        log_data = {
            "round": self.current_round,
            "task_info": self.current_task_info,
            "elapsed": elapsed,
            "point_pressed": point_pressed,
            "alarm_triggered": self.alarm_triggered,
            "assembly_status": self.assembly_status,
            "game_score": self.game_widget.score
        }

        if self.evaluated:
            self._write_csv_row(log_data)
            self.pending_log = None
        else:
            self.pending_log = log_data

        self._request_handover_feedback()
        self.active_collection_pt = None
        last = self.current_round >= self.max_rounds
        # the robot is told where the next round's piece goes (round N+1: odd = point 1, even = point 2)
        self.round_complete_cb(point_pressed, None if last else (1 if (self.current_round + 1) % 2 else 2))

        # Check if all 8 rounds (or training rounds) are complete
        if self.current_round >= self.max_rounds:
            self.game_widget.stop()
            self.flush_pending_log()
            if HANDOVER_FEEDBACK:                         # let the last feedback be seen, then the scoreboard
                self.phase = "FINISHING"
                QTimer.singleShot(3000, lambda: self.condition_complete_cb(self.game_widget.score))
            else:
                self.condition_complete_cb(self.game_widget.score)
        else:
            self.handover_label.setText(t("advance"))
            self._enter_play_to_checkpoint()

    def record_evaluation(self, is_correct: bool, source: str = "researcher"):
        if self.current_round == 0 or self.evaluated:
            return

        self.evaluated = True
        self.assembly_status = "correct" if is_correct else "incorrect"
        send_marker(f"Assembly_Evaluated_{self.assembly_status}")
        send_marker(f"Assembly_Evaluation_Source_{source}_Round_{self.current_round}")

        if is_correct:
            self.game_widget.score += 100
        self._give_handover_feedback_if_waiting()       # the sound / message come at the handover button

        if self.pending_log is not None:
            self.pending_log["assembly_status"] = self.assembly_status
            self.pending_log["game_score"] = self.game_widget.score
            self._write_csv_row(self.pending_log)
            self.pending_log = None

    def remote_verdict(self, round_number: int, is_correct: bool):
        """Verdict from live_evaluator.py (camera PC). Only used for the round it belongs to."""
        if round_number != self.current_round:
            send_marker(f"Remote_Verdict_Ignored_Round_{round_number}_Current_{self.current_round}")
            return
        if state.training_active:                       # training is practice: cues only, never evaluated
            send_marker(f"Remote_Verdict_Ignored_Training_Round_{round_number}")
            return
        self.record_evaluation(is_correct, source="camera")

    def remote_camera_lost(self, round_number: int):
        """The camera PC lost its camera during this round and could not judge the tray: logged as camera_lost,
        no points, no handover feedback (a wrong 'incorrect' would mislead the participant)."""
        if round_number != self.current_round or self.evaluated:
            return
        self.evaluated = True
        self.assembly_status = "camera_lost"
        send_marker(f"Assembly_Not_Judged_Camera_Lost_Round_{round_number}")
        if self.feedback_wanted is not None and self.feedback_wanted[0] == round_number:
            self.feedback_wanted = None
        if self.pending_log is not None:
            self.pending_log["assembly_status"] = self.assembly_status
            self._write_csv_row(self.pending_log)
            self.pending_log = None

    def remote_practice_result(self, round_number: int, is_correct: bool):
        """Training result from the camera PC: only used for the feedback at the handover (no points, no log)."""
        if not state.training_active or round_number != self.current_round:
            return
        self.practice_result = (round_number, is_correct)
        self._give_handover_feedback_if_waiting()

    # ------------------------------------------------------------------ handover feedback (F13 / F14)
    def _round_result(self):
        """True / False once the assembly of the current round is judged, else None."""
        if state.training_active:
            r = self.practice_result
            return r[1] if r is not None and r[0] == self.current_round else None
        return {"correct": True, "incorrect": False}.get(self.assembly_status)

    def _request_handover_feedback(self):
        if not HANDOVER_FEEDBACK:
            return
        self.feedback_wanted = (self.current_round, time.perf_counter())
        self._give_handover_feedback_if_waiting()

    def _give_handover_feedback_if_waiting(self):
        w = self.feedback_wanted
        if w is None or w[0] != self.current_round:
            return
        if time.perf_counter() - w[1] > HANDOVER_FEEDBACK_WAIT_SECONDS:
            self.feedback_wanted = None
            send_marker(f"Handover_Feedback_Skipped_Late_Round_{self.current_round}")
            return
        ok = self._round_result()
        if ok is None:
            return                                       # verdict not there yet: given when it arrives
        self.feedback_wanted = None
        text = t("fb_correct" if ok else "fb_incorrect") + ("  +100" if ok and not state.training_active else "")
        self.game_widget.show_banner(text, "#15803D" if ok else "#B42318", 2.5)
        if ok:
            audio_sys.play_participant(correct_audio)
        else:
            audio_sys.play_both(incorrect_audio)
        send_marker(f"Handover_Feedback_Round_{self.current_round}_{'correct' if ok else 'incorrect'}")

    def _wrong_point(self, point_pressed):
        send_marker(f"Handover_Wrong_Point_Pressed_{point_pressed}_Expected_{self.active_collection_pt}"
                    f"_Round_{self.current_round}")
        now = time.perf_counter()
        if not WRONG_POINT_FEEDBACK or now - self._wrong_point_at < 1.0:     # no repeats when held / mashed
            return
        self._wrong_point_at = now
        pt_name, key_hint = self._point_names()
        self.game_widget.show_banner(t("fb_wrong_point", pt=pt_name, key=key_hint), "#B45309", 2.5)
        audio_sys.play_participant(error_cue_audio)

    def remote_battery_cue(self, round_number: int, slot: int, is_correct: bool, cam_ms: int = -1, link_ms: int = -1):
        """A battery was seen in a slot (live_evaluator.py): confirm or alert with the condition's cue.
        cam_ms: camera frame -> message sent; link_ms: sent -> received here (-1 = unknown)."""
        if round_number != self.current_round or self.phase not in ("DUAL_ASSEMBLY", "DELIVERY_PAUSE"):
            return
        channels = channels_for(self.get_scenario_cb())
        play_feedback(channels, is_correct, radio=self.game_widget)
        result = "correct" if is_correct else "incorrect"
        send_marker(
            f"Battery_Cue_Round_{round_number}_Slot_{slot}_{result}"
            f"_{'+'.join(channels) or 'none'}_{state.audio_cue_mode}_CamMs_{cam_ms}_LinkMs_{link_ms}"
        )

    def flush_pending_log(self):
        if self.pending_log is not None:
            self._write_csv_row(self.pending_log)
            self.pending_log = None

    def _write_csv_row(self, log_dict):
        if state.training_active and not LOG_TRAINING_CSV:
            return

        log_dir = os.path.join(base_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)

        if self.session_csv_path is None:
            try:
                subj_int = int(state.subject_number)
                subj_str = f"s{subj_int:02d}"
            except ValueError:
                subj_str = f"s_{state.subject_number}"
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"{subj_str}_{state.current_condition}_{timestamp}.csv"
            self.session_csv_path = os.path.join(log_dir, filename)

        file_exists = os.path.isfile(self.session_csv_path)
        with open(self.session_csv_path, mode='a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow([
                    "subject", "condition", "difficulty", "round",
                    "task_info", "time_taken_s", "handover_point",
                    "overtime_alarm", "assembly_status", "game_score", "game_mode"
                ])
            writer.writerow([
                state.subject_number,
                state.current_condition,
                state.difficulty,
                log_dict["round"],
                log_dict["task_info"],
                round(log_dict["elapsed"], 3),
                log_dict["point_pressed"],
                log_dict["alarm_triggered"],
                log_dict["assembly_status"],
                log_dict["game_score"],
                state.game_mode
            ])

    def _point_names(self):
        n = 1 if self.active_collection_pt == 1 else 2
        return t("point", n=n), t("key_left") if n == 1 else t("key_right")

    def _deliver_hint(self):
        pt_name, key_hint = self._point_names()
        return t("deliver_hint", s=DELIVERY_WINDOW_SECONDS, pt=pt_name, key=key_hint)

    def keyPressEvent(self, event):
        if event.isAutoRepeat():
            return
        if event.key() == Qt.Key_Left:
            self.game_widget.press(0)
        elif event.key() == Qt.Key_Down:         # middle button (was the Up arrow)
            self.game_widget.press(1)
        elif event.key() == Qt.Key_Right:
            self.game_widget.press(2)
        elif event.key() == Qt.Key_D:
            self.trigger_deliver()
        else:
            super().keyPressEvent(event)
