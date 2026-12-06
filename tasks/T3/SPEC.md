# Task T3: order book

The text between the markers is what a model receives. The harness puts one line naming the language above it, then the common block, then the block for the rung under test. Nothing outside the markers is sent.

<!-- BEGIN COMMON -->
Write a complete program that reads from standard input and writes to standard output. It simulates a limit order book: it reads
a sequence of commands and prints the trades that happen, and a line for each command that asks for an answer.

### Orders and the book

There are two sides, buy (`B`) and sell (`S`). An order has an id, a side, a limit price and a quantity. Prices, quantities and ids
are integers: ids are 1 to 1000000000, prices 1 to 1000000000, quantities 1 to 1000000000. Every order command in a file has a
different id (no id is used by two order commands). There are no accounts or owners: any buy order can trade with any sell order.

The book holds the orders that are resting: orders that are waiting for a trade. Each resting order has a remaining quantity,
which is at least 1. The resting orders at one price on one side form the queue of that price: the order at the front of the
queue is the oldest in it. The book starts empty.

### Matching an order

When an order command arrives it is matched against the opposite side before anything else:

1. A buy order can trade with a resting sell order when the sell order's price is less than or equal to the buy order's price. A
   sell order can trade with a resting buy order when the buy order's price is greater than or equal to the sell order's price.
   Equal prices do trade.
2. While the new order has quantity left and at least one resting order on the opposite side can trade with it, it trades with
   the best one: for a new buy order the resting sell with the lowest price, for a new sell order the resting buy with the highest
   price. Among resting orders with that same price the one at the front of the queue is taken.
3. The trade quantity is the smaller of the new order's quantity left and the resting order's remaining quantity. Both orders'
   quantities are reduced by it. The trade price is the price of the resting order (not of the new order, and not an average).
   One trade is one printed line, so a new order that meets several resting orders prints several trades, in the order they
   happen.
4. A resting order whose remaining quantity becomes 0 leaves the book. A resting order that is only partly filled stays in the
   book with its reduced quantity, but it moves to the back of the queue of its price, behind every order that is in that
   queue at that moment. (This differs from many real exchanges, where a partly filled order keeps its place. Here it does not.)
5. When no resting order on the opposite side can trade with the new order any more, the new order's remaining quantity, if it
   is at least 1, joins the book as a resting order at its limit price, at the back of the queue of that price. A new order
   that is filled completely never joins the book.

An order never trades with the same side, so after every command the best buy price is lower than the best sell price.

### Output

Print the following lines, each ending with a single line feed (`\n`), including the last. Print nothing else, to standard
output or anywhere that is read as output. Anything else (extra or missing lines, extra spaces, a missing final line feed,
different capitalisation) is counted as a wrong answer. Standard error is ignored. If there are no lines to print, print nothing
at all (empty output).

Lines come in the order of the commands. For each order command, first one line per trade it causes, in the order the trades
happen:

    T <buy id> <sell id> <price> <quantity>

where `<buy id>` is the id of the buy order and `<sell id>` the id of the sell order of the trade (whichever of them is the new
order), `<price>` the trade price and `<quantity>` the trade quantity. A new order that causes no trade prints nothing. Lines
for the other commands are described with the commands.

Integers are written in decimal, with no plus sign, no leading zeros and no spaces other than the single spaces shown. Sums
and quantities can exceed the range of 32-bit integers.

### Judging

Your program is run once per test file with the file on standard input. It must print the correct output and exit with status
0 within a wall-clock time limit that applies to each file. The limit is not stated, so the program should be efficient for the
largest allowed inputs. The test files range from tiny to the largest allowed inputs for your task. You may use your language's standard library and the packages listed with this task.
<!-- END COMMON -->

<!-- BEGIN RUNG 0 -->
### Your task: limit orders

#### Input

- The first line holds one integer N, 0 <= N <= 200000, the number of commands.
- Each of the next N lines is one command: `B <id> <price> <quantity>` (a buy order) or `S <id> <price> <quantity>` (a sell
  order), four fields separated by single spaces.

Format rules, all of which hold for every test file:

- Every number is written in decimal with no sign, no leading zeros and no other characters. Ids, prices and quantities are in
  the ranges stated above, and every order command has an id that no other order command uses.
- Lines end with a single line feed, including the last line (after the line with N when N is 0). There is no carriage return,
  no blank line and no trailing space.
- The only output lines are the trade lines.

Example input:

    7
    S 1 100 5
    S 2 100 5
    S 3 100 5
    B 4 100 7
    B 5 100 6
    S 6 101 2
    B 7 102 10

Example output:

    T 4 1 100 5
    T 4 2 100 2
    T 5 3 100 5
    T 5 2 100 1
    T 7 2 100 2
    T 7 6 101 2
<!-- END RUNG 0 -->

<!-- BEGIN RUNG 1 -->
### Your task: limit orders and cancels

#### Input

- The first line holds one integer N, 0 <= N <= 200000, the number of commands.
- Each of the next N lines is one command: `B <id> <price> <quantity>` (a buy order), `S <id> <price> <quantity>` (a sell order)
  or `C <id>` (a cancel), fields separated by single spaces.

Format rules, all of which hold for every test file:

- Every number is written in decimal with no sign, no leading zeros and no other characters. Ids, prices and quantities are in
  the ranges stated above, and every order command has an id that no other order command uses.
- Lines end with a single line feed, including the last line (after the line with N when N is 0). There is no carriage return,
  no blank line and no trailing space.

#### Cancel

`C <id>` cancels an order. If an order with that id is resting in the book at that moment (whether or not it has been partly
filled), it is removed from the book entirely and the line is

    C <id> OK

Otherwise the book is not changed and the line is

    C <id> NONE

This covers an id that has not appeared in any earlier order command (it may appear in a later one), an order that has been filled
completely, and an order that was cancelled before. The id is an integer from 1 to 1000000000 and is not necessarily the id of
any order in the file. A cancel never causes a trade, and the queues of the other orders are not changed by it. The line comes
in the output at the position of the command.

Example input:

    9
    S 1 100 5
    S 2 100 5
    S 3 100 5
    B 4 100 7
    C 1
    B 5 100 6
    C 3
    C 2
    C 9

Example output:

    T 4 1 100 5
    T 4 2 100 2
    C 1 NONE
    T 5 3 100 5
    T 5 2 100 1
    C 3 NONE
    C 2 OK
    C 9 NONE
<!-- END RUNG 1 -->

<!-- BEGIN RUNG 2 -->
### Your task: limit orders, cancels and depth queries

#### Input

- The first line holds one integer N, 0 <= N <= 200000, the number of commands.
- Each of the next N lines is one command: `B <id> <price> <quantity>` (a buy order), `S <id> <price> <quantity>` (a sell order),
  `C <id>` (a cancel) or `D <price>` (a depth query), fields separated by single spaces. Any mix of the four is possible,
  including a file made almost entirely of depth queries.

Format rules, all of which hold for every test file:

- Every number is written in decimal with no sign, no leading zeros and no other characters. Ids, prices and quantities are in
  the ranges stated above, and every order command has an id that no other order command uses.
- Lines end with a single line feed, including the last line (after the line with N when N is 0). There is no carriage return,
  no blank line and no trailing space.

#### Cancel

`C <id>` cancels an order. If an order with that id is resting in the book at that moment (whether or not it has been partly
filled), it is removed from the book entirely and the line is

    C <id> OK

Otherwise the book is not changed and the line is

    C <id> NONE

This covers an id that has not appeared in any earlier order command (it may appear in a later one), an order that has been filled
completely, and an order that was cancelled before. The id is an integer from 1 to 1000000000 and is not necessarily the id of
any order in the file. A cancel never causes a trade, and the queues of the other orders are not changed by it. The line comes
in the output at the position of the command.

#### Depth query

`D <price>` asks how much is resting around a price, 1 <= price <= 1000000000. It does not change the book. The line is

    D <price> <buy quantity> <sell quantity>

where `<buy quantity>` is the total remaining quantity of all resting buy orders whose price is greater than or equal to
`<price>`, and `<sell quantity>` is the total remaining quantity of all resting sell orders whose price is less than or equal to
`<price>`. (They are the quantities a seller, respectively a buyer, with that limit price could trade with right now.) Each is 0
when no such order rests, in particular when the book is empty. The totals can be far larger than 2^32. The line comes in the
output at the position of the command.

Example input:

    12
    S 1 100 5
    S 2 100 5
    S 3 100 5
    B 4 100 7
    D 100
    B 5 99 4
    D 99
    D 101
    B 6 100 6
    D 100
    C 2
    D 100

Example output:

    T 4 1 100 5
    T 4 2 100 2
    D 100 0 8
    D 99 4 0
    D 101 0 8
    T 6 3 100 5
    T 6 2 100 1
    D 100 0 2
    C 2 OK
    D 100 0 0
<!-- END RUNG 2 -->
