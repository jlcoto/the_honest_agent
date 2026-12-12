"""An AgentClient that evaluates a Google model (Gemini) against a live MCP server -- the
same loop as AnthropicMCPAgentClient (anthropic_agent_runner.py), on Google's Interactions
API.

Gemini gets the MCP server's tools only as function tools, built from the live tool list,
so every call runs here: through the run's tool caller (sql_guard, tool_timeout) and the
record, like Claude's and GPT's. The Interactions API can also reach an MCP server itself
(an `mcp_server` tool), or run as an agent or in an environment; then the loop would run at
Google, past all three, so none of those is ever sent.

Every call is recorded as Google sent and returned it (raw.py); derive.py turns the record
into the one conversation format the rest of honest-agent reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .agent_runner import AgentClient
from .llm import GEMINI_INTERACTIONS, MCP_TOOL, effort_params, gemini_client

if TYPE_CHECKING:
    from .raw import EvalRecorder

# How an interaction can end that the loop can go on from: done, cut off (derive.py reports
# it), or waiting for the tool results. Any other status stops the eval.
_STATUSES_TO_READ = ("completed", "incomplete", "requires_action")


class InteractionStopped(Exception):
    """Gemini's interaction ended in a status the loop can't go on from."""


def _mcp_tool_to_gemini_schema(tool: Any) -> dict:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description or "",
        "parameters": tool.input_schema,
    }


def _input_step(step: Any) -> dict:
    """A step Gemini returned as the input step that sends it back, unchanged: a thought
    keeps its signature, which Gemini needs to go on reasoning."""
    return step.model_dump(mode="json", by_alias=True)


def _stopped(status: str, response: Any) -> str:
    if status == "requires_continuation":
        return (
            "Gemini paused its reply (status requires_continuation); honest-agent doesn't resume "
            "paused replies yet. See agent_trace for what it returned."
        )
    errors = "; ".join(str(getattr(error, "message", error)) for error in response.errors or [])
    return f"Gemini's interaction ended with status {status}" + (f": {errors}" if errors else ".")


class GeminiAgentClient(AgentClient):
    """Gemini as the agent on the Interactions API, with the tools of a live,
    already-connected `mcp.Client`. Nothing is stored at Google between steps
    (`store: false`): each call sends the whole conversation, the model's thought steps
    included as Google returned them, which Gemini needs back with the tool results."""

    def __init__(
        self,
        mcp_client,
        model: str,
        tools: list,
        max_tool_steps: int = 5,
        instructions: str | None = None,
        effort: str | None = None,
        client: Any = None,
    ):
        self._gemini = client or gemini_client()
        self._mcp = mcp_client
        self._model = model
        self._tools = [_mcp_tool_to_gemini_schema(t) for t in tools]
        self._max_tool_steps = max_tool_steps
        # The server's instructions, sent as the system instruction.
        self._optional: dict = {"system_instruction": instructions} if instructions else {}
        # Unset: nothing is sent, and the model runs at its own default thinking level.
        self._effort = effort
        self._optional |= effort_params(GEMINI_INTERACTIONS, effort)

    async def run(self, prompt: str, record: EvalRecorder) -> None:
        steps: list[dict] = [{"type": "user_input", "content": [{"type": "text", "text": prompt}]}]
        already_recorded = 0  # steps earlier events hold: past requests, and responses
        for _ in range(self._max_tool_steps):
            # No max_output_tokens: it also counts thought tokens, so a cap can cut off the
            # answer itself.
            request = {
                "model": self._model,
                "tools": [tool["name"] for tool in self._tools],  # in full in raw.runs.tools_offered
                "input": steps[already_recorded:],
            }
            if "system_instruction" in self._optional:
                request["system"] = "server instructions"  # in full in raw.runs.settings
            if self._effort:
                request["effort"] = self._effort
            response = await record.call(
                "model_call",
                GEMINI_INTERACTIONS,
                request,
                self._gemini.interactions.create(
                    model=self._model, input=steps, tools=self._tools, store=False, **self._optional
                ),
            )
            if response.status not in _STATUSES_TO_READ:
                raise InteractionStopped(_stopped(response.status, response))
            # Every step goes back in order (thoughts, output, function calls): Gemini needs
            # its thoughts back unchanged.
            steps += [_input_step(step) for step in response.steps or []]
            already_recorded = len(steps)  # the steps just added are that call's response
            calls = [step for step in response.steps or [] if step.type == "function_call"]
            # A reply cut off is the reply (derive.py reports it): its calls can be cut off too.
            if not calls or response.status == "incomplete":
                return

            for call in calls:
                arguments = call.arguments or {}
                result = await record.call(
                    "tool_call",
                    MCP_TOOL,
                    {"tool_use_id": call.id, "name": call.name, "arguments": arguments},
                    self._mcp.call_tool(call.name, arguments),
                )
                text = "\n".join(block.text for block in result.content if getattr(block, "type", None) == "text")
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": call.id,
                        "name": call.name,
                        "result": text,
                        "is_error": bool(result.is_error),
                    }
                )
