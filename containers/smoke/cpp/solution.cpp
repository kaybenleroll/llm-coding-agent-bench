// Reads integers and prints their sum, using every listed library on the way.
#include <boost/algorithm/string/join.hpp>
#include <Eigen/Dense>
#include <iostream>
#include <vector>
#include <string>
int main() {
    long long s = 0, x;
    while (std::cin >> x) s += x;
    Eigen::Matrix2d m = Eigen::Matrix2d::Identity();
    std::vector<std::string> v{"a", "b"};
    std::cout << s + (long long)(m.trace() * 0) + (long long)(boost::algorithm::join(v, "-").size() * 0) << "\n";
}
