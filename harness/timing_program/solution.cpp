// The timing program. It solves no benchmark task: it does a fixed amount of
// arithmetic, memory reads that wait for each other, sorting and hash table work
// on one core, so that the speeds of two machines can be compared. It reads
// nothing and prints one checksum (expected.out). It uses about 80 MB.
//
// The published timing result belongs to exactly this file and the container
// version it ran in. Changing either means measuring again.
#include <algorithm>
#include <cstdint>
#include <iostream>
#include <numeric>
#include <unordered_map>
#include <vector>

static std::uint64_t next(std::uint64_t &state) {  // splitmix64
    std::uint64_t z = (state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

int main() {
    std::uint64_t state = 1, sum = 0;

    // Arithmetic, with a division by a value the compiler cannot know.
    volatile std::uint64_t divisor = 1000000007ULL;
    const std::uint64_t modulus = divisor;
    std::uint64_t power = 1;
    for (int i = 0; i < 60000000; i++) {
        power = (power * (next(state) % modulus + 2)) % modulus;
        sum += power;
    }

    // Reads over 32 MB, each address taken from the read before it. The table is
    // one single cycle (Sattolo's shuffle).
    std::vector<std::uint32_t> chain(1u << 23);
    std::iota(chain.begin(), chain.end(), 0u);
    for (std::size_t i = chain.size() - 1; i > 0; i--)
        std::swap(chain[i], chain[next(state) % i]);
    std::uint32_t at = 0;
    for (int i = 0; i < 4000000; i++) {
        at = chain[at];
        sum = sum * 31 + at;
    }

    // Sorting.
    std::vector<std::uint32_t> values(4000000);
    for (int round = 0; round < 2; round++) {
        for (auto &value : values) value = static_cast<std::uint32_t>(next(state));
        std::sort(values.begin(), values.end());
        for (std::size_t i = 0; i < values.size(); i += 997) sum = sum * 31 + values[i];
    }

    // A hash table: inserts, then lookups that mostly succeed.
    std::unordered_map<std::uint32_t, std::uint32_t> counts;
    for (int i = 0; i < 1000000; i++) counts[static_cast<std::uint32_t>(next(state) % 600000)]++;
    for (int i = 0; i < 2000000; i++) {
        auto found = counts.find(static_cast<std::uint32_t>(next(state) % 700000));
        if (found != counts.end()) sum += found->second;
    }

    std::cout << sum << "\n";
}
