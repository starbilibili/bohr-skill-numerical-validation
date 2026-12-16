"""Centered finite difference for a synthetic polynomial."""
import csv


def solve(grid, h=0.125):
    with open(grid, encoding="utf-8") as stream:
        xs = [float(row["x"]) for row in csv.DictReader(stream)]
    values = [((x + h) ** 2 - (x - h) ** 2) / (2 * h) for x in xs]
    return {"x": xs, "pred": values}
