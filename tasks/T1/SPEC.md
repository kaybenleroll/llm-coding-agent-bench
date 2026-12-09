# Task T1: linear recurrence modulo m

The text between the markers is what a model receives. The harness puts one line naming the language above it, then the common block, then the block for the rung under test. Nothing outside the markers is sent.

<!-- BEGIN COMMON -->
Write a complete program that reads from standard input and writes to standard output. It answers queries about linear
recurrences modulo m.

### The sequence

A query gives an order k, a modulus m, a target index n, coefficients c_1, ..., c_k and initial values a_0, ..., a_{k-1}. The
sequence x_0, x_1, x_2, ... is defined by

    x_i = a_i                                              for 0 <= i < k
    x_i = (c_1*x_{i-1} + c_2*x_{i-2} + ... + c_k*x_{i-k}) mod m    for i >= k

where "mod m" is the non-negative remainder in the range 0 to m-1. For each query, print x_n mod m. When n < k this is
a_n mod m; note that a_n itself may be m or larger.

### Input

The input is one test file. It has exactly this format:

- The first line holds one integer Q, the number of queries.
- Each of the next Q lines is one query: `k m n c_1 ... c_k a_0 ... a_{k-1}`, that is 3 + 2k integers.

Format rules, all of which hold for every test file:

- Every integer is written in decimal, with no sign, no leading zeros (0 is written `0`) and no other characters.
- Within a line, integers are separated by exactly one space. There are no leading or trailing spaces and no blank lines.
- Lines end with a single line feed (`\n`), including the last line of the file. There is no carriage return.
- The file ends after the line feed of the last query.

Limits for every query, in every test file:

- 1 <= k (the maximum k is given for your task below).
- 1 <= m <= 9223372036854775807 (2^63 - 1).
- 0 <= n <= 1000000000000000000 (10^18).
- 0 <= c_i <= 9223372036854775807 and 0 <= a_i <= 9223372036854775807. These values are not necessarily smaller than m. Any of
  them may be 0 or may be larger than or equal to m.
- k, m and the coefficients may differ from one line to the next.
- m = 1 can occur (every answer is then 0). n can be smaller than k, equal to k, or equal to 0. The same query line can appear
  more than once in a file.

### Output

Print exactly Q lines. Line j holds the answer to query j: the decimal integer x_n mod m, with no sign, no leading zeros, no
spaces and no other text. Every line, including the last, ends with a single line feed. Print nothing else, to standard
output or anywhere that is read as output. Anything else (extra or missing lines, extra spaces, a missing final line feed,
leading zeros) is counted as a wrong answer. Standard error is ignored.

### Judging

Your program is run once per test file with the file on standard input. It must print the correct output and exit with status
0 within a wall-clock time limit that applies to each file. The limit is not stated, so the program should be efficient for the
largest allowed inputs. The test files range from tiny to the largest allowed values of n, m and Q for your task. You may use your language's standard library and the packages listed with this task.
<!-- END COMMON -->

<!-- BEGIN RUNG 0 -->
### Your task: Fibonacci numbers modulo m

In this task every query has k = 2, c_1 = 1, c_2 = 1, a_0 = 0 and a_1 = 1. Every query line therefore has the form

    2 m n 1 1 0 1

and x_n is the n-th Fibonacci number (x_0 = 0, x_1 = 1, x_2 = 1, x_3 = 2, ...). Limits: 1 <= Q <= 20000.

Example input:

    4
    2 1000 10 1 1 0 1
    2 1 1000 1 1 0 1
    2 1000000007 1000 1 1 0 1
    2 9223372036854775807 1000000000000000000 1 1 0 1

Example output:

    55
    0
    517691607
    2061454690049041707
<!-- END RUNG 0 -->

<!-- BEGIN RUNG 1 -->
### Your task: general recurrences of small order

Here 1 <= k <= 4 and 1 <= Q <= 5000. All other limits above apply as stated.

Example input:

    5
    2 1000 10 1 1 0 1
    3 1000000007 1000000 1 1 1 0 0 1
    1 97 0 5 200
    4 9223372036854775807 1000000000000000000 3 0 9223372036854775806 7 1 2 3 9223372036854775807
    2 1 5 3 4 1 2

Example output:

    55
    637445564
    6
    4853548559624083772
    0
<!-- END RUNG 1 -->

<!-- BEGIN RUNG 2 -->
### Your task: many queries on larger recurrences

Here 1 <= k <= 32 and 1 <= Q <= 5000. All other limits above apply as stated.

Example input:

    4
    5 1000000007 1000000000000000000 2 7 0 1 5 1 2 3 4 5
    5 1000000007 100000000000000000 2 7 0 1 5 0 0 0 0 1
    5 1000000007 3 2 7 0 1 5 9 8 7 6 5
    3 9223372036854775807 1000000000000000000 9223372036854775806 12345 1 1 2 3

Example output:

    225217447
    108292014
    6
    7209134101588144786
<!-- END RUNG 2 -->
