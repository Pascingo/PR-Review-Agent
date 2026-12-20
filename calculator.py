import ast


def calculate(expression: str) -> float:
    """Evaluate a number or list typed into the web form."""
    return ast.literal_eval(expression)
