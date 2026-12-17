// Stops every bash tool call at AGENT_COMMAND_S seconds (default 120), whatever the model asked for.
// Loaded with "pi -e". Pi runs the tool with the input as this handler leaves it; the model's own
// message keeps the arguments it wrote.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
	const limit = Number(process.env.AGENT_COMMAND_S) || 120;
	pi.on("tool_call", async (event) => {
		if (event.toolName !== "bash") return;
		const input = event.input as { timeout?: number };
		const asked = input.timeout;
		input.timeout = typeof asked === "number" && asked > 0 && asked < limit ? asked : limit;
	});
}
