#!/usr/bin/env bash
# End-to-end test: a pi model drives a real GUI (Calculator) in the VM using only winbench tools.
# Usage: scripts/e2e-calc.sh <provider/model>   Log: ~/winbench/e2e-<timestamp>.log
set -uo pipefail
MODEL="${1:?usage: scripts/e2e-calc.sh <provider/model>}"
LOG="$HOME/winbench/e2e-$(date +%Y%m%d-%H%M%S).log"
mkdir -p "$HOME/winbench"
PROMPT='Use only the winbench tools (they control a Windows 11 VM). Task: open the Windows Calculator on the VM (start calc.exe, then wait_for its window), compute 12 times 34 by clicking the calculator buttons (use screen_describe to find the elements, then ui_click or ui_invoke on them), read the result from the calculator display with screen_describe, write the result as text to C:\bench\calc-result.txt using write_text, confirm it with read_text, then close the Calculator window. Finally answer with one line: "RESULT=<number>".'
echo "model=$MODEL log=$LOG"
pi -p --model "$MODEL" "$PROMPT" </dev/null 2>&1 | tee "$LOG"
echo "exit=${PIPESTATUS[0]}"
