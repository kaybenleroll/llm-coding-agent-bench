// Reads integers and prints their sum, using every listed library on the way.
import * as fs from "fs";
import { Heap } from "@datastructures-js/heap";
import { MinPriorityQueue } from "@datastructures-js/priority-queue";
import { parse } from "csv-parse/sync";
import _ from "lodash";
import BTree from "sorted-btree";
import type { Dispatcher } from "undici-types";

function check(ok: boolean): void {
  if (!ok) throw new Error("a library gave a wrong answer");
}

const nums: number[] = fs.readFileSync(0, "utf8").split(/\s+/).filter((x) => x.length > 0).map(Number);

const queue = new MinPriorityQueue<number>((v) => v);
const heap = new Heap<number>((a, b) => a - b);
const tree = new BTree<number, number>();
for (const n of nums) {
  queue.enqueue(n);
  heap.insert(n);
  tree.set(n, n);
}
check(queue.size() === nums.length && heap.size() === nums.length);
check(queue.dequeue() === Math.min(...nums));
check(tree.minKey() === Math.min(...nums));
const rows: string[][] = parse('a,"b,c"\n');
check(rows[0].length === 2 && rows[0][1] === "b,c");
const method: Dispatcher.HttpMethod = "GET";
check(method.length === 3);
console.log(_.sum(nums));
