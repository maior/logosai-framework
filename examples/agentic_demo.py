"""Agentic AI in ~60 lines: an agent that thinks, calls a tool, and hands work to another agent.

    python examples/agentic_demo.py

- `calculator` is an agent with one tool (safe arithmetic). It runs the agent loop:
  model → tool call → result back into the conversation → model again → answer.
- `planner` has a tool `ask_agent`, which is `call_agent` — it hands the math to `calculator`.
Every step is printed, so you can watch the loop. Uses the model in ~/.logosai/config.json.
"""
import ast
import asyncio
import operator

from logosai import SimpleAgent

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.USub: operator.neg, ast.Pow: operator.pow}


def safe_eval(expr: str) -> float:
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in OPS:
            return OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in OPS:
            return OPS[type(n.op)](ev(n.operand))
        raise ValueError(f"not arithmetic: {expr}")
    return float(ev(ast.parse(expr, mode="eval").body))


class Calculator(SimpleAgent):
    agent_name = "calculator"
    agent_description = "Does arithmetic exactly, with a calculate tool."

    async def handle(self, query, context=None):
        def calculate(expression: str) -> str:
            result = safe_eval(expression)
            print(f"      [calculator] tool calculate({expression!r}) = {result}")
            return str(result)
        tools = [{"name": "calculate", "description": "Evaluate an arithmetic expression exactly.",
                  "parameters": {"expression": {"type": "string", "description": "e.g. (287000*1.1)/7"}}}]
        return await self.run_with_tools(query, tools, {"calculate": calculate},
                                         system_prompt="Use the calculate tool for every number you report.")


class Planner(SimpleAgent):
    agent_name = "planner"
    agent_description = "Plans and answers; delegates math to the calculator agent."

    async def handle(self, query, context=None):
        async def ask_agent(agent_id: str, question: str) -> str:
            print(f"   [planner] call_agent({agent_id!r}, {question!r})")
            reply = await self.call_agent(agent_id, question)          # agent → agent
            print(f"   [planner] ← {agent_id}: {reply.get('answer')!r}")
            return str(reply.get("answer"))
        tools = [{"name": "ask_agent", "description": "Ask another agent. Available: 'calculator' for exact arithmetic.",
                  "parameters": {"agent_id": {"type": "string", "description": "agent to ask"},
                                 "question": {"type": "string", "description": "what to ask it"}}}]
        return await self.run_with_tools(query, tools, {"ask_agent": ask_agent},
                                         system_prompt="Never do arithmetic yourself. Ask the calculator agent.")


async def main():
    calculator, planner = Calculator(), Planner()
    calculator.id, planner.id = "calculator", "planner"
    planner._agent_registry = {"calculator": calculator, "planner": planner}   # ACP does this for you
    q = "Dinner for 7 people costs 287,000 won plus a 10% tip. How much does each person pay?"
    print(f"> {q}")
    result = await planner.process(q)
    print(f"= {result.content.get('answer')}")


if __name__ == "__main__":
    asyncio.run(main())
