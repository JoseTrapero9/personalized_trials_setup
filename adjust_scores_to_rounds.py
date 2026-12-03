"""Adjust the leaderboard points of subjects who played more rounds than the current MAX_ROUNDS_PER_CONDITION.

Some subjects played 8 rounds per condition before it was changed to 7. Their points (general leaderboard) are set
to what they had right after round 7, i.e. what they would have finished with in a 7-round condition (the condition
ends at the 7th handover). Run it on the GUI PC, in the project folder:

    python adjust_scores_to_rounds.py                  # DRY RUN: shows what would change, writes nothing
    python adjust_scores_to_rounds.py --apply          # changes logs/leaderboard_general.json (backup first)
    python adjust_scores_to_rounds.py --subjects 3 5   # only these subjects
    python adjust_scores_to_rounds.py --rounds 7       # target number of rounds (default: config.MAX_ROUNDS_PER_CONDITION)

Where the numbers come from: logs/sXX_<condition>_<YYYYmmdd_HHMMSS>.csv (one row per round, written by the GUI;
game_score = the condition's points right after that round's handover, including the +75 delivery bonus and the
+100 of a correct battery). If a subject ran a condition more than once, the newest file is used, like the
leaderboard (a repeated condition replaces the old points). Training is not in the leaderboard and not touched.

Writes logs/score_adjustment_<time>.csv (subject, condition, rounds played, old points, new points). The per-round
CSV logs and the radio logs are NOT changed (raw data; drop round 8 in the analysis if needed).
"""

import argparse
import csv
import glob
import json
import os
import re
import shutil
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
LEADERBOARD = os.path.join(LOG_DIR, "leaderboard_general.json")
CONDITIONS = ["baseline", "audio", "haptic", "audio_haptic"]
FILE_RE = re.compile(r"^s(\d+|_.+)_(" + "|".join(sorted(CONDITIONS, key=len, reverse=True)) + r")_(\d{8}_\d{6})\.csv$")


def default_rounds():
    try:
        from config import MAX_ROUNDS_PER_CONDITION
        return int(MAX_ROUNDS_PER_CONDITION)
    except Exception:
        return 7


def round_logs(log_dir):
    """{(subject, condition): newest per-round CSV}. Subject as the GUI wrote it ('4', not 's04')."""
    newest = {}
    for path in glob.glob(os.path.join(log_dir, "s*.csv")):
        m = FILE_RE.match(os.path.basename(path))
        if not m:                                   # radio logs (s04_audio_radio_...), questionnaires, ... skipped
            continue
        try:
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        except Exception as e:
            print(f"  ! cannot read {os.path.basename(path)}: {e}")
            continue
        if not rows or "round" not in rows[0] or "game_score" not in rows[0]:
            continue
        subject = str(rows[0].get("subject", "")).strip() or m.group(1).lstrip("0")
        key = (subject, m.group(2))
        if key not in newest or m.group(3) > newest[key][0]:
            newest[key] = (m.group(3), path, rows)
    return {k: (v[1], v[2]) for k, v in newest.items()}


def score_after_round(rows, n):
    """game_score of round n (the last row of that round if it appears twice), else None."""
    hit = [r for r in rows if str(r.get("round", "")).strip() == str(n)]
    if not hit:
        return None
    try:
        return int(round(float(hit[-1]["game_score"])))
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--rounds", type=int, default=default_rounds(), help="target rounds per condition")
    ap.add_argument("--subjects", nargs="+", help="only these subject numbers (default: everybody)")
    ap.add_argument("--log-dir", default=LOG_DIR, help="the GUI's logs folder (default: logs/ of this project)")
    args = ap.parse_args()
    board_path = os.path.join(args.log_dir, "leaderboard_general.json")
    wanted = {s.lstrip("0") or "0" for s in args.subjects} if args.subjects else None

    try:
        with open(board_path, encoding="utf-8") as f:
            board = json.load(f)
    except FileNotFoundError:
        print(f"No leaderboard at {board_path} - nothing to adjust.")
        return
    subjects = board.get("subjects", {})
    logs = round_logs(args.log_dir)

    report, changes = [], 0
    print(f"Target: {args.rounds} rounds per condition. {'APPLYING changes.' if args.apply else 'DRY RUN (nothing is written; add --apply).'}\n")
    print(f"{'subject':>7}  {'condition':<13} {'rounds':>6}  {'old':>6}  {'new':>6}  note")
    for subj in sorted(subjects, key=lambda s: (len(s), s)):
        if wanted is not None and (subj.lstrip("0") or "0") not in wanted:
            continue
        entry = subjects[subj]
        for cond in sorted(entry.get("conditions", {}), key=lambda c: CONDITIONS.index(c) if c in CONDITIONS else 99):
            old = int(entry["conditions"][cond])
            log = logs.get((subj, cond)) or logs.get((subj.lstrip("0"), cond))
            if log is None:
                note, new, played = "no round log found - unchanged", old, ""
            else:
                path, rows = log
                rounds_played = [int(r["round"]) for r in rows if str(r.get("round", "")).strip().isdigit()]
                played = max(rounds_played) if rounds_played else 0
                last = score_after_round(rows, played) if played else None
                if played <= args.rounds:
                    note, new = "already <= target - unchanged", old
                else:
                    new = score_after_round(rows, args.rounds)
                    if new is None:
                        note, new = f"round {args.rounds} missing in {os.path.basename(path)} - unchanged", old
                    else:
                        note = f"score after round {args.rounds} ({os.path.basename(path)})"
                        if last is not None and abs(last - old) > 150:
                            note += f"; NOTE last round in the log had {last}, leaderboard {old}: check this run"
                        if new != old:
                            changes += 1
                            entry["conditions"][cond] = new
            print(f"{subj:>7}  {cond:<13} {played!s:>6}  {old:>6}  {new:>6}  {note}")
            report.append({"subject": subj, "condition": cond, "rounds_played": played, "old_points": old,
                           "new_points": new, "target_rounds": args.rounds, "note": note})
        total_old = sum(r["old_points"] for r in report if r["subject"] == subj)
        total_new = sum(r["new_points"] for r in report if r["subject"] == subj)
        if total_old != total_new:
            print(f"{'':>7}  {'TOTAL':<13} {'':>6}  {total_old:>6}  {total_new:>6}")

    if not report:
        print("No matching subjects in the leaderboard.")
        return
    print(f"\n{changes} condition score(s) {'changed' if args.apply else 'would change'}.")
    if not args.apply:
        return
    stamp = time.strftime("%Y%m%d_%H%M%S")
    report_path = os.path.join(args.log_dir, f"score_adjustment_{stamp}.csv")
    with open(report_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(report[0]))
        w.writeheader()
        w.writerows(report)
    if changes:
        backup = board_path.replace(".json", f"_backup_{stamp}.json")
        shutil.copy2(board_path, backup)
        tmp = board_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(board, f, indent=2)
        os.replace(tmp, board_path)
        print(f"Leaderboard updated: {board_path}\nBackup of the old one: {backup}")
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()
