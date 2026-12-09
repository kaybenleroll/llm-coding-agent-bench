"""Correct: prints the sum of the integers on standard input."""
import sys

print(sum(int(x) for x in sys.stdin.read().split()))
