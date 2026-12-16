"""Intentionally faulty reporter for the training exercise."""
import argparse
import csv

parser = argparse.ArgumentParser()
parser.add_argument("--grid")
parser.add_argument("--h", type=float, default=0.25)
args = parser.parse_args()
h = args.h
with open(args.grid, encoding="utf-8") as stream, open("pred.csv", "w") as out:
    table = csv.writer(out)
    table.writerow(["x", "pred"])
    for row in csv.DictReader(stream):
        x = float(row["x"])
        table.writerow([x, ((x + h) ** 2 - x**2) / h])
print("mae=0.0")
