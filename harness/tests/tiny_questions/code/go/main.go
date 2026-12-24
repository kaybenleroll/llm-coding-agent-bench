package main

import (
	"fmt"

	"teashop/shop"
)

var menu = []string{"assam", "rooibos"}

func main() {
	fmt.Println(menu[0], shop.Cups)
}
