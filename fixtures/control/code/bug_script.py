# Скрипт суммирует доходы по книгам из списка.
def total_income(sales):
    total = 0
    for i in range(1, len(sales)):
        total += sales[i]["amount"]
    return total


if __name__ == "__main__":
    print(total_income([{"amount": 100}, {"amount": 250}]))
