// Reads integers and prints their sum, using every listed library on the way.
import com.google.common.collect.ImmutableList;
import it.unimi.dsi.fastutil.longs.LongArrayList;
import java.util.Scanner;
import org.apache.commons.collections4.bag.HashBag;
import org.apache.commons.lang3.StringUtils;
import org.apache.commons.math3.stat.StatUtils;
import org.jgrapht.alg.shortestpath.DijkstraShortestPath;
import org.jgrapht.graph.DefaultEdge;
import org.jgrapht.graph.SimpleGraph;

class Main {
    static void check(boolean ok) {
        if (!ok) {
            throw new AssertionError("a library gave a wrong answer");
        }
    }

    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        LongArrayList values = new LongArrayList();
        while (in.hasNextLong()) {
            values.add(in.nextLong());
        }
        long sum = 0;
        for (long v : values) {
            sum += v;
        }
        check(ImmutableList.copyOf(values).size() == values.size());
        check(new HashBag<>(values).size() == values.size());
        check(StringUtils.repeat("ab", 2).equals("abab"));
        check(StatUtils.sum(values.longStream().asDoubleStream().toArray()) == sum);
        // The shortest path needs jheaps at run time.
        SimpleGraph<Integer, DefaultEdge> graph = new SimpleGraph<>(DefaultEdge.class);
        graph.addVertex(0);
        graph.addVertex(1);
        graph.addEdge(0, 1);
        check(DijkstraShortestPath.findPathBetween(graph, 0, 1).getLength() == 1);
        System.out.println(sum);
    }
}
