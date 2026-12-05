"""legato: a fast computer-use runtime for any OpenAI-compatible model. https://legato.computer

    result = legato.run("Find the weather in Tokyo tomorrow")       # the model and desktop `legato setup` saved
    print(result.answer, result.report())

    agent = legato.Harness(model, base_url, api_key)                 # or choose each part yourself
    result = agent.run(task, legato.local(background="Safari"))      # one app's window on a Mac, in the background
    result = agent.run(task, legato.local())                          # this whole screen
    result = agent.run(task, legato.attach(sandbox))                  # a cloud desktop or any sandbox
    agent = legato.Harness(model, base_url, api_key, tools=[legato.tools.bash(env)])   # a shell beside the screen
"""
from legato import config, providers, tools
from legato._version import __version__
from legato.actions import Action, parse
from legato.agent import agent_for, run
from legato.desktops.env import DesktopError, DesktopStartError, Env, Obs, attach
from legato.loop.delegate import Planner
from legato.loop.harness import Harness, RunResult, RunStatus, Usage, computer_tool
from legato.desktops.background import local
from legato.desktops.settle import Waiter, wrap
from legato.tools import Tool
from legato.loop.check import check_model

config.check_model = check_model     # legato.config.check_model, where callers have it; config can't import the loop

__all__ = ["Action", "DesktopError", "DesktopStartError", "Env", "Harness", "Obs", "Planner", "RunResult", "RunStatus",
           "Tool", "Usage", "Waiter", "agent_for", "attach", "computer_tool", "config", "local", "parse", "providers",
           "run", "tools", "wrap"]
