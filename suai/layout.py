"""Layout of the vacuum system (config/layout.csv): what is connected to what, in order along each line.

Taken from the panes of the Vacuum Supervisor. Given to the language model as a few lines, so that it knows which
stations are neighbours and which valve separates two volumes; also usable by code (neighbours, order of a line).
"""
import csv
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
LINES = {"CB": "Central Building (towers around BS)", "MC": "Mode cleaner", "NORTH": "North arm, from the CB to the North End",
         "WEST": "West arm, from the CB to the West End", "SQZ": "Squeezing line, from the DET tower",
         "REMOTE": "Remote scroll pumping line (roughing), with its valve to each item",
         "ASIDE": "Not on the main tubes (TUBE1500W: experimental tube near the main west tube at mid arm)"}


def rows(path=None):
    p = pathlib.Path(path) if path else ROOT / "config" / "layout.csv"
    if not p.exists():
        return []
    with open(p) as f:
        return list(csv.DictReader((l for l in f if l.strip() and not l.startswith("#")), delimiter=";"))


def neighbours(item, path=None):
    """[(other item, valve or '', line)] connected to an item."""
    out = []
    for r in rows(path):
        if r["a"] == item:
            out.append((r["b"], r["via"], r["line"]))
        elif r["b"] == item:
            out.append((r["a"], r["via"], r["line"]))
    return out


def text(path=None):
    """The layout in a few lines: chains where a line is a chain, branches otherwise."""
    rs = rows(path)
    out = []
    for line in dict.fromkeys(r["line"] for r in rs):
        mine = [r for r in rs if r["line"] == line]
        if line == "ASIDE":                                 # beside a line, not connected to it
            out.append("%s: %s" % (LINES[line], ", ".join("%s, beside %s, not connected to it" % (r["b"], r["a"]) for r in mine)))
            continue
        link = lambda r: " -[%s]- " % r["via"] if r["via"] else " - "
        chain, branches = [], []
        for r in mine:                                      # rows are written outwards: follow them while they chain
            if line in ("CB", "REMOTE"):                     # a star, not a chain: list the connections
                branches.append(r)
            elif not chain:
                chain = [r["a"], link(r), r["b"]]
            elif r["a"] == chain[-1]:
                chain += [link(r), r["b"]]
            else:
                branches.append(r)
        s = "%s: %s" % (LINES.get(line, line), "".join(chain))
        if branches:
            s += ("; also " if chain else "") + ", ".join("%s%s%s" % (r["a"], link(r), r["b"]) for r in branches)
        out.append(s)
    if out:
        out.append("(Items are rack names: VAC_<item>_... ; -[X]- = valve X between them, - = same vacuum; "
                   "TUBE300N, TUBE300W are not installed yet; LINK_DET is the RGA of the DET tower, "
                   "its controller in the LINK rack.)")
    return "\n".join(out)


if __name__ == "__main__":
    print(text())
