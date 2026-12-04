// Reads integers and prints their sum, using every listed library on the way.
package main

import (
	"bufio"
	"fmt"
	"os"

	"github.com/emirpasic/gods/lists/arraylist"
	"github.com/google/btree"
	"golang.org/x/exp/constraints"
	"golang.org/x/exp/maps"
	"golang.org/x/exp/slices"
	"gonum.org/v1/gonum/floats"
	"gonum.org/v1/gonum/graph/path"
	"gonum.org/v1/gonum/graph/simple"
	"gonum.org/v1/gonum/mat"
	"gonum.org/v1/gonum/stat"
)

func largest[T constraints.Ordered](v []T) T {
	return slices.Max(v)
}

func check(ok bool) {
	if !ok {
		panic("a library gave a wrong answer")
	}
}

func main() {
	list := arraylist.New()
	tree := btree.NewOrderedG[int](8)
	r := bufio.NewReader(os.Stdin)
	var values []float64
	var x int
	for {
		if _, err := fmt.Fscan(r, &x); err != nil {
			break
		}
		list.Add(x)
		tree.ReplaceOrInsert(x)
		values = append(values, float64(x))
	}
	sum := 0
	for _, v := range list.Values() {
		sum += v.(int)
	}
	check(tree.Len() <= list.Size())
	check(largest([]int{1, 3, 2}) == 3)
	check(len(maps.Keys(map[int]int{1: 1})) == 1)
	check(floats.Sum(values) == float64(sum))
	check(stat.Mean(values, nil)*float64(len(values)) == float64(sum))
	check(mat.Sum(mat.NewVecDense(len(values), values)) == float64(sum))
	g := simple.NewWeightedUndirectedGraph(0, 0)
	g.SetWeightedEdge(g.NewWeightedEdge(simple.Node(0), simple.Node(1), 2))
	check(path.DijkstraFrom(simple.Node(0), g).WeightTo(1) == 2)
	fmt.Println(sum)
}
