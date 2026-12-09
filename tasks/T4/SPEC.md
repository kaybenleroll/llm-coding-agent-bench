# Task T4: shortest distances and shortest-path counts

The text between the markers is what a model receives. The harness puts one line naming the language above it, then the common block, then the block for the rung under test. Nothing outside the markers is sent.

<!-- BEGIN COMMON -->
Write a complete program that reads from standard input and writes to standard output. It reads a directed graph with weighted
edges and, for every node, finds the length of the shortest path from node 1 and the number of different shortest paths.

### The graph

The nodes are numbered 1 to N. Every edge is directed, from a node u to a node v, and has an integer weight w with
0 <= w <= 1000000000 (rung 0 allows only w >= 1, see below). The length of a path is the sum of the weights of its edges, so it
can be far larger than 32 bits. A path is a sequence of edges, each starting where the previous one ended; a path with no edges
is allowed and has length 0.

The input guarantees that no cycle has total weight 0: following edges in a closed loop always adds a positive total weight.

For a node v, the distance D(v) is the smallest length of a path from node 1 to v. A shortest path to v is a path from node 1 to
v of length D(v). Two paths are different if they differ in at least one edge, so two edges that join the same pair of nodes
with the same weight are two different edges and give different paths. Node 1 has distance 0 and exactly one shortest path (the
path with no edges). If v cannot be reached from node 1, it has no distance and no shortest paths.

The number of shortest paths to a node can be astronomically large, so it is reported modulo 1000000007.

### Output

Print the following lines, each ending with a single line feed (`\n`), including the last. Print nothing else, to standard
output or anywhere that is read as output. Anything else (extra or missing lines, extra spaces, a missing final line feed)
is counted as a wrong answer. Standard error is ignored.

1. N lines, for the nodes 1, 2, ..., N in that order. The line for node v is `D(v) C(v)`, two integers separated by one space,
   where D(v) is the distance and C(v) is the number of shortest paths to v modulo 1000000007. For a node that cannot be reached
   from node 1 the line is `-1 0`.
2. Then one line per query (see the task below), in input order.

Integers are written in decimal, with a minus sign only for the value -1, no plus sign, no leading zeros and no spaces other
than the one separating the two numbers. A reachable node can have C(v) = 0 when its true number of paths is a multiple of
1000000007; the distance still tells the two cases apart.

### Judging

Your program is run once per test file with the file on standard input. It must print the correct output and exit with status
0 within a wall-clock time limit that applies to each file. The limit is not stated, so the program should be efficient for the
largest allowed inputs. The test files range from tiny to the largest allowed inputs for your task. You may use your language's standard library and the packages listed with this task.
<!-- END COMMON -->

<!-- BEGIN RUNG 0 -->
### Your task: positive weights

#### Input

- The first line holds two integers N and M separated by one space, 1 <= N <= 200000 and 0 <= M <= 500000: the number of nodes
  and edges.
- Each of the next M lines is one edge: `u v w`, three integers separated by single spaces, an edge from u to v of weight w, with
  1 <= u, v <= N.
- The next line holds the integer Q, which is always `0` in this task. The file ends after it.

Format rules, all of which hold for every test file:

- In this task 1 <= w <= 1000000000, there is no edge from a node to itself, and no two edges have the same pair (u, v).
- Numbers are written in decimal with no sign, no leading zeros and no other characters.
- Lines end with a single line feed, including the last line. There is no carriage return and there are no blank lines.

Example input:

    6 8
    1 2 4
    1 3 2
    3 2 2
    2 4 3
    3 4 5
    4 5 1
    3 5 9
    6 1 1
    0

Example output:

    0 1
    4 2
    2 1
    7 3
    8 3
    -1 0
<!-- END RUNG 0 -->

<!-- BEGIN RUNG 1 -->
### Your task: zero weights and repeated edges

#### Input

- The first line holds two integers N and M separated by one space, 1 <= N <= 200000 and 0 <= M <= 500000: the number of nodes
  and edges.
- Each of the next M lines is one edge: `u v w`, three integers separated by single spaces, an edge from u to v of weight w, with
  1 <= u, v <= N.
- The next line holds the integer Q, which is always `0` in this task. The file ends after it.

Format rules, all of which hold for every test file:

- Here 0 <= w <= 1000000000: an edge of weight 0 is allowed. Edges from a node to itself (u = v) are allowed, and so are several
  edges with the same pair (u, v), with equal or different weights. The no-zero-weight-cycle guarantee holds, so a node's own
  edge always has weight at least 1, and the edges of weight 0 never form a cycle.
- Numbers are written in decimal with no sign, no leading zeros and no other characters.
- Lines end with a single line feed, including the last line. There is no carriage return and there are no blank lines.

Example input:

    6 11
    1 2 0
    1 3 0
    3 2 0
    2 4 3
    3 4 3
    4 5 1
    4 5 1
    5 5 2
    1 4 3
    6 1 1
    6 6 1
    0

Example output:

    0 1
    0 2
    0 1
    3 4
    4 8
    -1 0
<!-- END RUNG 1 -->

<!-- BEGIN RUNG 2 -->
### Your task: shortest paths and paths through a node

#### Input

- The first line holds two integers N and M separated by one space, 1 <= N <= 200000 and 0 <= M <= 500000: the number of nodes
  and edges.
- Each of the next M lines is one edge: `u v w`, three integers separated by single spaces, an edge from u to v of weight w, with
  1 <= u, v <= N and 0 <= w <= 1000000000.
- The next line holds the integer Q, 0 <= Q <= 100000, the number of queries.
- Each of the next Q lines holds one integer x with 1 <= x <= N.

Edges of weight 0, edges from a node to itself and several edges with the same pair (u, v) are all allowed, and the
no-zero-weight-cycle guarantee holds. Numbers and lines are written as in the other tasks: decimal, no sign, no leading zeros,
single spaces, a single line feed ending every line including the last, no blank lines.

#### Queries

The query x asks for the number of shortest paths from node 1 to node N that pass through node x, modulo 1000000007. A shortest
path from node 1 to node N is a path of length D(N); it passes through x if x is one of the nodes it visits (node 1 and node N
included). If node N cannot be reached from node 1, every answer is 0. The answer for each query is printed on its own line, after
the N node lines. A query may repeat.

Example input:

    6 11
    1 2 0
    1 3 0
    3 2 0
    2 4 3
    3 4 3
    4 5 1
    4 5 1
    5 5 2
    1 4 3
    5 6 2
    6 6 1
    6
    4
    3
    6
    1
    5
    2

Example output:

    0 1
    0 2
    0 1
    3 4
    4 8
    6 8
    8
    4
    8
    8
    8
    4
<!-- END RUNG 2 -->
