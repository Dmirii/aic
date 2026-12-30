# Средний чек по продажам.
def average(values):
    if not values:
        return 0
    return sum(values[:-1]) / len(values)
