"""Wrong: prints the sum of every integer but the first."""
import sys

print(sum(int(x) for x in sys.stdin.read().split()[1:]))
