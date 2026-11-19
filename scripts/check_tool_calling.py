
"""Check whether the configured model supports OpenAI-style tool calling.

Run from the repository root (with -m, so `pr_reviewer` can be imported):
    python -m scripts.check_tool_calling

The script offers the model one tool (`count_lines`) and asks a question it
can only answer by calling that tool. It shows each step of the exchange:
1. the model asks for a tool call,
2. our code runs the tool and sends back the result,
3. the model writes a final answer using that result.
"""

import json

from dotenv import load_dotenv

from pr_reviewer.backend.llm_backend import backend_from_env

# A tiny "file system" so the test needs no real files.
FAKE_FILES = {"app.py": "import os\n\ndef main():\n    print('hi')\n\nmain()\n"}


def count_lines(path: str) -> str:
    """The tool: return the number of lines in a (fake) file."""
    if path not in FAKE_FILES:
        return f"Error: file {path!r} not found"
    return str(len(FAKE_FILES[path].splitlines()))


# Description of the tool in the JSON-schema format the API expects.
# The model only sees this description, never the Python function itself.
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "count_lines",
            "description": "Count the number of lines in a file of the repository.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "File path"}},
                "required": ["path"],
            },
        },
    }
]


def main() -> None:
    load_dotenv()
    backend = backend_from_env()
    client = backend.get_client()
    print(f"Testing {backend}\n")

    messages: list[dict] = [
        {"role": "user", "content": "How many lines does app.py have? Use the tool."}
    ]

    # Step 1: the model should answer with a tool call instead of text.
    response = client.chat.completions.create(
        model=backend.model_name, messages=messages, tools=TOOLS
    )
    message = response.choices[0].message

    if not message.tool_calls:
        print("RESULT: no tool call. The model answered with text instead:")
        print(f"  {message.content!r}")
        print("-> Tool calling is not supported (or the model ignored the tool).")
        return

    call = message.tool_calls[0]
    args = json.loads(call.function.arguments)
    print(f"Step 1 - model requests: {call.function.name}({args})")

    # Step 2: run the tool and send the result back, linked by tool_call_id.
    result = count_lines(**args)
    print(f"Step 2 - tool returns:   {result}")
    messages.append(message.model_dump(exclude_none=True))
    messages.append({"role": "tool", "tool_call_id": call.id, "content": result})

    # Step 3: the model uses the tool result to answer.
    final = client.chat.completions.create(
        model=backend.model_name, messages=messages, tools=TOOLS
    )
    print(f"Step 3 - final answer:   {final.choices[0].message.content!r}")
    print("\nRESULT: tool calling works (expected answer: 6 lines).")


if __name__ == "__main__":
    main()
