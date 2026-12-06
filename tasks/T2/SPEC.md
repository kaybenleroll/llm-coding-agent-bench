# Task T2: record aggregation

The text between the markers is what a model receives. The harness puts one line naming the language above it, then the common block, then the block for the rung under test. Nothing outside the markers is sent.

<!-- BEGIN COMMON -->
Write a complete program that reads from standard input and writes to standard output. It reads a file of records and prints
statistics per group of records.

### Records

A record has four fields: a first key k1, a second key k2, a timestamp t and a value v. The pair (k1, k2) is the record's group.
Keys are strings of 0 to 12 bytes, each byte a printable ASCII character (codes 32 to 126). An empty key is allowed. The
timestamp t is an integer with 0 <= t <= 1000000000. The value v is an integer with |v| <= 1000000000.

Rule for repeated timestamps: if several records have the same k1, k2 and t, only the last of them in the file counts. The
earlier ones are ignored entirely, as if they were not in the file. Everything below refers only to the records that count.

### Group statistics

For a group, let its counted records have values v_1, ..., v_c (c >= 1). The statistics are

    count  = c
    sum    = v_1 + ... + v_c
    min    = the smallest v_i
    max    = the largest v_i
    mean   = floor(sum / count)

where floor rounds toward minus infinity and the division is exact integer arithmetic, so mean is an integer: for example the
mean for sum -7 and count 2 is -4, and for sum 7 and count 2 it is 3. No floating-point numbers appear anywhere.

### Output

Print the following lines, each ending with a single line feed (`\n`), including the last. Print nothing else, to standard
output or anywhere that is read as output. Anything else (extra or missing lines, extra spaces, a missing final line feed,
different capitalisation) is counted as a wrong answer. Standard error is ignored.

1. One line with the integer G, the number of groups that have at least one counted record.
2. G lines, one per group, in this order: by k1 ascending, and among equal k1 by k2 ascending. Keys are compared as sequences of
   bytes by byte value (unsigned, 0 to 255), a key that is a proper prefix of another sorting first. The comparison does not
   depend on locale, letter case or any joined form of the two keys. Each line is

       k1,k2,count,sum,min,max,mean

   where a key is written as is, except that a key containing a comma or a double quote is written inside double quotes with
   each double quote inside it doubled (the key `a,b` is written `"a,b"`, the key `say "hi"` is written `"say ""hi"""`).
   A key without a comma or double quote is never quoted, whatever the input looked like.
3. Then one line per query (see the task below), in input order.

Integers are written in decimal, with a minus sign only for negative numbers, no plus sign, no leading zeros and no spaces.

### Judging

Your program is run once per test file with the file on standard input. It must print the correct output and exit with status
0 within a wall-clock time limit that applies to each file. The limit is not stated, so the program should be efficient for the
largest allowed inputs. The test files range from tiny to the largest allowed inputs for your task. You may use your language's standard library and the packages listed with this task.
<!-- END COMMON -->

<!-- BEGIN RUNG 0 -->
### Your task: plain records

#### Input

- The first line holds one integer N, 0 <= N <= 100000, the number of records.
- Each of the next N lines is one record: `k1,k2,t,v`, four fields separated by single commas.
- The next line holds the integer Q, which is always `0` in this task. The file ends after it.

Format rules, all of which hold for every test file:

- Keys contain no comma and no double quote. There are no double quotes anywhere in the file.
- t and v are written in decimal with no sign, no leading zeros (0 is written `0`) and no other characters. In this task v >= 0.
- Fields are taken exactly as written: spaces inside a key are part of the key, and there is no trimming.
- Lines end with a single line feed, including the last line. There is no carriage return and there are no blank lines.

Example input:

    6
    b,x,5,10
    a,y,1,4
    a,x,7,0
    b,x,5,12
    a,x,2,3
    b,x,9,1
    0

Example output:

    3
    a,x,2,3,0,3,1
    a,y,1,4,4,4,4
    b,x,2,13,1,12,6
<!-- END RUNG 0 -->

<!-- BEGIN RUNG 1 -->
### Your task: quoted fields and negative values

#### Input

- The first line holds one integer N, 0 <= N <= 100000, the number of records.
- Each of the next N lines is one record: `k1,k2,t,v`, four fields separated by single commas.
- The next line holds the integer Q, which is always `0` in this task. The file ends after it.

Format rules, all of which hold for every test file:

- A field is either unquoted or quoted. An unquoted field contains no comma and no double quote. A quoted field starts and ends
  with a double quote; inside it a double quote is written as two double quotes, and commas and spaces are ordinary characters.
  The value of a quoted field is the text between the outer quotes with each doubled quote read as one. A quoted field is
  followed directly by a comma or by the end of the line. Any field may be quoted, including a field that does not need it, and
  including t and v.
- The value of t is written in decimal with no sign, no leading zeros (0 is written `0`). The value of v is written in decimal
  with no leading zeros and a leading minus sign when negative; `-0` and a plus sign do not occur. In this task v may be negative.
- Fields are taken exactly as written: spaces inside a key are part of the key, and there is no trimming.
- Lines end with a single line feed, including the last line. There is no carriage return and there are no blank lines. A
  record is on one line, so a key never contains a line feed.

Example input:

    6
    "a,b",x,5,-10
    a,"say ""hi""",1,"4"
    "a,b",x,7,0
    "a,b",x,5,-13
    a,"",2,-3
    "a,b","x",9,1
    0

Example output:

    3
    a,,1,-3,-3,-3,-3
    a,"say ""hi""",1,4,4,4,4
    "a,b",x,3,-12,-13,1,-4
<!-- END RUNG 1 -->

<!-- BEGIN RUNG 2 -->
### Your task: records and range queries

#### Input

- The first line holds one integer N, 0 <= N <= 100000, the number of records.
- Each of the next N lines is one record: `k1,k2,t,v`, four fields separated by single commas.
- The next line holds the integer Q, 0 <= Q <= 20000, the number of queries.
- Each of the next Q lines is one query: `k1,k2,lo,hi`, four fields separated by single commas, with 0 <= lo <= hi <= 1000000000.
  The two keys are written in the same way as keys in records.

Format rules, all of which hold for every test file:

- A field is either unquoted or quoted. An unquoted field contains no comma and no double quote. A quoted field starts and ends
  with a double quote; inside it a double quote is written as two double quotes, and commas and spaces are ordinary characters.
  The value of a quoted field is the text between the outer quotes with each doubled quote read as one. A quoted field is
  followed directly by a comma or by the end of the line. Any field may be quoted, including a field that does not need it, and
  including t, v, lo and hi.
- The values of t, lo and hi are written in decimal with no sign, no leading zeros (0 is written `0`). The value of v is written
  in decimal with no leading zeros and a leading minus sign when negative; `-0` and a plus sign do not occur.
- Fields are taken exactly as written: spaces inside a key are part of the key, and there is no trimming.
- Lines end with a single line feed, including the last line. There is no carriage return and there are no blank lines. A
  record or query is on one line, so a key never contains a line feed.
- The file ends after the last query line (after the Q line when Q is 0).

#### Queries

A query asks about the counted records of the group (k1, k2) whose timestamp t satisfies lo <= t <= hi (both ends included).
The query line of output is

    count,sum,min,max,mean

computed over exactly those records, with the same definitions as for a group. If there is no such record (the group does not
exist, or no counted record of it has a timestamp in the range), the line is

    0,0,NA,NA,NA

The query does not change anything; the records that count are the same for every query. The line for each query comes in the
output after the G group lines, in the order of the queries.

Example input:

    7
    b,x,5,10
    a,y,1,4
    a,x,7,0
    b,x,5,-12
    a,x,2,3
    b,x,9,1
    "a,b",x,3,6
    5
    b,x,0,5
    a,x,3,6
    a,x,0,1000000000
    "a,b",x,3,3
    c,z,0,0

Example output:

    4
    a,x,2,3,0,3,1
    a,y,1,4,4,4,4
    "a,b",x,1,6,6,6,6
    b,x,2,-11,-12,1,-6
    1,-12,-12,-12,-12
    0,0,NA,NA,NA
    2,3,0,3,1
    1,6,6,6,6
    0,0,NA,NA,NA
<!-- END RUNG 2 -->
