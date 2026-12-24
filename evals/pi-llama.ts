// Lets the Pi evals use a llama.cpp server: LLAMA_URL (…/v1) and LLAMA_MODEL (its alias).
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
  pi.registerProvider("llama", {
    name: "llama.cpp", baseUrl: process.env.LLAMA_URL!, apiKey: "none", api: "openai-completions",
    models: [{ type: "chat", id: process.env.LLAMA_MODEL!, name: process.env.LLAMA_MODEL!, reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 131072, maxTokens: 32768 }],
  });
}
