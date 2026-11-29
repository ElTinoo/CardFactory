"""CardFactory worker.

A deliberately minimal relay: it fetches fully prepared LLM requests from the
server, sends them to the local engine (Ollama) and returns the raw answers.
It knows nothing about Anki, prompts or note types.
"""

__version__ = "0.1.0.dev0"
