"""Reads integers and prints their sum, using every listed library on the way."""
import sys

import dateutil.parser
import networkx
import numpy
import pandas
import scipy.sparse
import sortedcontainers
import tzdata

nums = [int(x) for x in sys.stdin.read().split()]
graph = networkx.path_graph(len(nums))
matrix = scipy.sparse.csr_matrix(numpy.eye(len(nums), dtype=numpy.int64))
ordered = sortedcontainers.SortedList(nums)
frame = pandas.DataFrame({"n": list(ordered)})
assert graph.number_of_nodes() == len(nums)
assert dateutil.parser.parse("2000-01-02").day == 2
assert tzdata.IANA_VERSION
print(int((matrix @ frame["n"].to_numpy()).sum()))
