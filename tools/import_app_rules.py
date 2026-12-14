#!/usr/bin/env python3
"""Build config/status_rules.csv from the Vacuum Supervisor app's notification list (DataSetNotification.java).

usage: import_app_rules.py PATH/TO/DataSetNotification.java OUT.csv
Each row is one channel with the condition under which the app raises a notification (NotificationData.java).
"""
import csv
import re
import sys

# rule per app element type: (rule keyword, meaning)
# The app notifies only when the value breaks the condition AND is a known code of the type's table
# (DataTypes.java), so each rule is the explicit list of codes that raise a notification.
RULES = {
    "LABEL_TURBO_BOX_STATUS_STRING": "in:1|2|6|7|8|10|14|15",  # excess speed, over voltage, ... TC controller error
    "LABEL_TURBO_BOX_2_STATUS_STRING": "ne0",      # bit field, 0 = no error (listed by the app but never evaluated there)
    "LABEL_TURBO_TEMP_STATUS_STRING": "in:1",      # 1 = excess temperature
    "LABEL_TURBO_TEMP_BOX_STATUS_STRING": "in:1",
    "LABEL_TURBO_POWER_STATUS_STRING": "ge_max",   # power in W at or above the limit
    "LABEL_GOLDEN_STATUS_STRING": "in:0|-1",       # 1 = OK, 0 = failure, -1 = channel missing
    "LABEL_RACK_STATUS_STRING": "in:-1|-2",        # 0 = OK, -1 / -2 = communication error
    "LABEL_VALVE_STATUS_STRING": "in:0|3|4|5|6|7", # 1 open, 2 closed; 0 moving, 3 comm error, 4-7 KO variants
    "LABEL_IPC_STATUS_STRING": "negative",
    "LABEL_IPC_ERROR_STRING": "ne0",
    "LABEL_OKFAILURE_STATUS_STRING": "in:1",       # 1 = failure
    "LABEL_FAILUREOK_STATUS_STRING": "in:0",       # 0 = failure
}

def main():
    src = open(sys.argv[1]).read()
    parts = re.split(r'name\.equals\("([^"]+)"\)', src)
    rows = []
    for i in range(1, len(parts), 2):
        for label, typ, chan, rest in re.findall(r'new DataElement\("([^"]*)",\s*Type\.(\w+),\s*"([^"]*)"([^)]*)\)', parts[i + 1]):
            nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
            limit = nums[-1] if RULES[typ] == "ge_max" and nums else ""
            rows.append((parts[i].replace(" Alert", ""), label, chan, RULES[typ], limit))
    with open(sys.argv[2], "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["category", "label", "channel", "rule", "limit"])
        w.writerows(rows)
    print("%d rules, %d distinct channels" % (len(rows), len({r[2] for r in rows})))


if __name__ == "__main__":
    main()
