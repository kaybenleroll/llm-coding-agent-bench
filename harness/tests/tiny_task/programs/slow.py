"""Correct but slow: waits three seconds before it prints the sum."""
import sys
import time

values = [int(x) for x in sys.stdin.read().split()]
time.sleep(3)
print(sum(values))
