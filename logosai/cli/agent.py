#!/usr/bin/env python3
"""
LogosAI ACP client CLI tool

This module provides a command-line interface for the LogosAI ACP client.
"""

import os
import sys
import json
import logging
import argparse
from typing import Dict, Any, Optional, List
import time

try:
    # Import the LogosAI ACP modules
    from logosai.acp import create_client, __version__
except ImportError:
    print("Could not find the LogosAI ACP modules.")
    sys.exit(1)

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("logosai-agent")


def parse_arguments():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="LogosAI ACP client tool",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    
    # Client settings
    parser.add_argument(
        "--url", 
        default="http://localhost:8080/jsonrpc", 
        help="ACP server URL"
    )
    parser.add_argument(
        "--timeout", 
        type=int, 
        default=30, 
        help="Request timeout (seconds)"
    )
    
    # Mode of operation
    subparsers = parser.add_subparsers(
        dest="command",
        help="Command to run",
        required=True
    )
    
    # query command
    query_parser = subparsers.add_parser(
        "query",
        help="Send a query to the agent"
    )
    query_parser.add_argument(
        "query_text",
        help="Query text to send"
    )
    query_parser.add_argument(
        "--context",
        help="Context information (JSON)"
    )
    query_parser.add_argument(
        "--output",
        choices=["text", "json", "pretty"],
        default="pretty",
        help="Output format (text: text only, json: raw JSON, pretty: pretty-printed)"
    )
    
    # agent info command
    info_parser = subparsers.add_parser(
        "info",
        help="Show agent information"
    )
    
    # server info command
    server_parser = subparsers.add_parser(
        "server",
        help="Show server information"
    )
    
    # generic method call command
    method_parser = subparsers.add_parser(
        "method",
        help="Call a custom method"
    )
    method_parser.add_argument(
        "method_name",
        help="Name of the method to call"
    )
    method_parser.add_argument(
        "--params",
        help="Method parameters (JSON)"
    )
    
    # interactive shell command
    shell_parser = subparsers.add_parser(
        "shell",
        help="Start an interactive shell"
    )
    shell_parser.add_argument(
        "--history-file",
        help="File path for saving the conversation history"
    )

    # new-agent scaffolding command (Phase 2, 2026-07-06)
    new_parser = subparsers.add_parser(
        "new",
        help="Create a new agent template (.py)"
    )
    new_parser.add_argument(
        "name",
        help="Agent name (snake_case recommended, e.g. weather_bot)"
    )
    new_parser.add_argument(
        "--dir",
        default=".",
        help="Where to create it (default: current directory)"
    )

    # Logging setup
    parser.add_argument(
        "--verbose",
        "-v", 
        action="store_true", 
        help="Enable verbose logging"
    )
    parser.add_argument(
        "--quiet", 
        "-q", 
        action="store_true", 
        help="Disable logging"
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored output"
    )
    
    # Version info
    parser.add_argument(
        "--version", 
        action="version", 
        version=f"LogosAI ACP Client v{__version__}",
        help="Print version and exit"
    )
    
    return parser.parse_args()


def configure_logging(verbose: bool, quiet: bool) -> None:
    """Set the logging level."""
    if quiet:
        logger.setLevel(logging.WARNING)
    elif verbose:
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.INFO)


def print_colored(text: str, color: str = None, no_color: bool = False):
    """Print colored text."""
    if no_color:
        print(text)
        return
        
    colors = {
        "red": "\033[91m",
        "green": "\033[92m",
        "yellow": "\033[93m",
        "blue": "\033[94m",
        "magenta": "\033[95m",
        "cyan": "\033[96m",
        "white": "\033[97m",
        "reset": "\033[0m"
    }
    
    if sys.platform == "win32":
        # Try to enable ANSI colors on Windows
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
        except (AttributeError, OSError):
            # Fall back to plain text when colors are unavailable
            print(text)
            return
    
    if color and color in colors:
        print(f"{colors[color]}{text}{colors['reset']}")
    else:
        print(text)


def format_json(data: Any, indent: int = 2) -> str:
    """Format JSON data."""
    return json.dumps(data, indent=indent, ensure_ascii=False)


def handle_query(client, args) -> int:
    """Handle the query command."""
    query_text = args.query_text
    
    # Parse the context
    context = None
    if args.context:
        try:
            context = json.loads(args.context)
        except json.JSONDecodeError:
            print_colored("Could not parse the context: it must be valid JSON", "red", args.no_color)
            return 1
    
    # Send the query
    logger.debug(f"Sending query: {query_text}")
    response = client.query(query_text, context)
    
    # Error handling
    if "error" in response:
        print_colored(f"Error: {response['error']}", "red", args.no_color)
        return 1
    
    # Print the result
    if args.output == "json":
        print(json.dumps(response))
    elif args.output == "text":
        if "result" in response and isinstance(response["result"], dict):
            result = response["result"]
            if "message" in result:
                print(result["message"])
            elif "content" in result and isinstance(result["content"], dict) and "answer" in result["content"]:
                print(result["content"]["answer"])
            else:
                print(format_json(result))
        else:
            print(format_json(response))
    else:  # pretty
        if "result" in response and isinstance(response["result"], dict):
            result = response["result"]
            
            # Decide the output format
            if "content" in result and isinstance(result["content"], dict):
                content = result["content"]
                
                if "answer" in content:
                    print_colored("\nResult:", "cyan", args.no_color)
                    print_colored(content["answer"], "white", args.no_color)
                    
                    if "key_points" in content and content["key_points"]:
                        print_colored("\nKey points:", "cyan", args.no_color)
                        for i, point in enumerate(content["key_points"], 1):
                            print_colored(f"{i}. {point}", "white", args.no_color)
                    
                    if "source" in content and content["source"]:
                        print_colored(f"\nSource: {content['source']}", "blue", args.no_color)
                        
                    if "confidence" in content:
                        confidence = content["confidence"]
                        color = "green" if confidence > 0.7 else "yellow" if confidence > 0.4 else "red"
                        print_colored(f"\nConfidence: {confidence}", color, args.no_color)
                else:
                    print_colored("\nResponse:", "cyan", args.no_color)
                    print(format_json(content))
            else:
                print_colored("\nResponse:", "cyan", args.no_color)
                if "message" in result:
                    print_colored(result["message"], "white", args.no_color)
                else:
                    print(format_json(result))
        else:
            print(format_json(response))
    
    return 0


def handle_info(client, args) -> int:
    """Handle the agent info command."""
    info = client.get_agent_info()
    
    if "error" in info:
        print_colored(f"Failed to get agent information: {info['error']}", "red", args.no_color)
        return 1
    
    print_colored("===== Agent Information =====", "green", args.no_color)
    print(f"ID: {info.get('agent_id', 'N/A')}")
    print(f"Name: {info.get('name', 'N/A')}")
    print(f"Type: {info.get('type', 'N/A')}")
    print(f"Description: {info.get('description', 'N/A')}")
    print(f"Model: {info.get('model', 'N/A')}")
    print(f"Initialized: {info.get('initialized', False)}")
    
    if "protocol" in info:
        print(f"Protocol: {info.get('protocol', 'N/A')}")
    if "server" in info:
        print(f"Server: {info.get('server', 'N/A')}")
        
    if "capabilities" in info and info["capabilities"]:
        print_colored("\nSupported capabilities:", "cyan", args.no_color)
        for cap in info["capabilities"]:
            print(f"- {cap}")
            
    if "api_config" in info and info["api_config"]:
        print_colored("\nAPI settings:", "cyan", args.no_color)
        for key, value in info["api_config"].items():
            print(f"- {key}: {value}")
    
    print_colored("=======================", "green", args.no_color)
    
    return 0


def handle_server(client, args) -> int:
    """Handle the server info command."""
    info = client.get_server_info()
    
    if "error" in info:
        print_colored(f"Failed to get server information: {info['error']}", "red", args.no_color)
        return 1
    
    print_colored("===== Server Information =====", "green", args.no_color)
    print(f"Server ID: {info.get('server_id', 'N/A')}")
    print(f"Version: {info.get('version', 'N/A')}")
    print(f"Protocol: {info.get('protocol', 'N/A')}")
    print(f"SDK version: {info.get('sdk_version', 'N/A')}")
    print(f"Uptime: {info.get('uptime', 'N/A')}")
    
    if "endpoints" in info and info["endpoints"]:
        print_colored("\nEndpoints:", "cyan", args.no_color)
        for name, url in info["endpoints"].items():
            print(f"- {name}: {url}")
    
    if "statistics" in info and info["statistics"]:
        print_colored("\nStatistics:", "cyan", args.no_color)
        stats = info["statistics"]
        for key, value in stats.items():
            print(f"- {key}: {value}")
    
    if "registered_methods" in info and info["registered_methods"]:
        print_colored("\nRegistered methods:", "cyan", args.no_color)
        for method in info["registered_methods"]:
            print(f"- {method}")
    
    print_colored("=======================", "green", args.no_color)
    
    return 0


def handle_method(client, args) -> int:
    """Handle the custom method call command."""
    method_name = args.method_name
    
    # Parse the parameters
    params = {}
    if args.params:
        try:
            params = json.loads(args.params)
        except json.JSONDecodeError:
            print_colored("Could not parse the parameters: they must be valid JSON", "red", args.no_color)
            return 1
    
    # Call the method
    logger.debug(f"Calling method: {method_name}")
    result = client.call_method(method_name, params)
    
    # Print the result
    if "error" in result:
        print_colored(f"Method call failed: {result['error']}", "red", args.no_color)
        return 1
        
    print_colored(f"===== Result of method '{method_name}' =====", "green", args.no_color)
    print(format_json(result))
    print_colored("=======================", "green", args.no_color)
    
    return 0


def handle_shell(client, args) -> int:
    """Handle the interactive shell command."""
    print_colored("\nLogosAI ACP interactive shell", "cyan", args.no_color)
    print_colored(f"Server: {args.url}", "blue", args.no_color)
    print_colored("Type 'exit' or 'quit', or press Ctrl+C, to end the session.", "yellow", args.no_color)
    print_colored("Type 'help' or '?' for help.\n", "yellow", args.no_color)
    
    # History file setup
    history_file = args.history_file
    history = []
    
    if history_file:
        try:
            # Load the history file
            if os.path.exists(history_file):
                with open(history_file, "r", encoding="utf-8") as f:
                    history = json.load(f)
                    print_colored(f"Loaded {len(history)} previous exchanges.", "blue", args.no_color)
        except Exception as e:
            logger.error(f"Error loading the history file: {str(e)}")
    
    # Session info
    session_start = time.time()
    query_count = 0
    
    # Shell main loop
    try:
        while True:
            try:
                user_input = input("> ")
                
                # Handle input
                user_input = user_input.strip()
                if not user_input:
                    continue
                
                # Exit commands
                if user_input.lower() in ("exit", "quit", "종료"):
                    session_duration = time.time() - session_start
                    print_colored(f"\nSession ended. (duration: {session_duration:.1f}s, queries: {query_count})", "yellow", args.no_color)
                    break
                
                # Help
                if user_input.lower() in ("help", "?", "도움말"):
                    print_colored("\nAvailable commands:", "cyan", args.no_color)
                    print("  help, ? - Show this help")
                    print("  exit, quit - Exit the program")
                    print("  info - Show agent information")
                    print("  server - Show server information")
                    print("  stats - Show client statistics")
                    print("  clear - Clear the screen")
                    print("  history - Show the conversation history")
                    print("  save - Save the conversation history")
                    print("  Anything else is sent to the agent as a query")
                    print()
                    continue
                
                # Agent info
                if user_input.lower() == "info":
                    handle_info(client, args)
                    continue
                
                # Server info
                if user_input.lower() == "server":
                    handle_server(client, args)
                    continue
                
                # Client statistics
                if user_input.lower() == "stats":
                    stats = client.get_client_stats()
                    print_colored("\n===== Client Statistics =====", "green", args.no_color)
                    for key, value in stats.items():
                        print(f"{key}: {value}")
                    print_colored("=======================", "green", args.no_color)
                    print()
                    continue
                
                # Clear the screen
                if user_input.lower() == "clear":
                    os.system("cls" if sys.platform == "win32" else "clear")
                    continue
                
                # Show history
                if user_input.lower() == "history":
                    if not history:
                        print_colored("No conversation history.", "yellow", args.no_color)
                    else:
                        print_colored("\n===== Conversation History =====", "green", args.no_color)
                        for i, entry in enumerate(history, 1):
                            print(f"{i}. Q: {entry['query']}")
                            print(f"   A: {entry.get('answer', '<no response>')}")
                            print()
                    continue
                
                # Save history
                if user_input.lower() == "save" and history_file:
                    try:
                        with open(history_file, "w", encoding="utf-8") as f:
                            json.dump(history, f, ensure_ascii=False, indent=2)
                        print_colored(f"Conversation history saved to {history_file}.", "green", args.no_color)
                    except Exception as e:
                        print_colored(f"Error saving the conversation history: {str(e)}", "red", args.no_color)
                    continue
                
                # Send a regular query
                query_count += 1
                print_colored(f"\n[Query #{query_count}]", "blue", args.no_color)
                
                # Send the query
                start_time = time.time()
                response = client.query(user_input)
                response_time = time.time() - start_time
                
                # Record for history
                entry = {"query": user_input, "timestamp": time.time()}
                
                # Print the result
                if "error" in response:
                    print_colored(f"Error: {response['error']}", "red", args.no_color)
                    entry["error"] = response["error"]
                else:
                    if "result" in response and isinstance(response["result"], dict):
                        result = response["result"]
                        content = result.get("content", {})
                        
                        if isinstance(content, dict) and "answer" in content:
                            answer = content["answer"]
                            print_colored(f"\n{answer}", "cyan", args.no_color)
                            entry["answer"] = answer
                            
                            if args.verbose:
                                if "source" in content and content["source"]:
                                    print(f"\nSource: {content['source']}")
                                
                                if "key_points" in content and content["key_points"]:
                                    print("\nKey points:")
                                    for point in content["key_points"]:
                                        print(f"- {point}")
                                    
                                if "confidence" in content:
                                    confidence = content["confidence"]
                                    color = "green" if confidence > 0.7 else "yellow" if confidence > 0.4 else "red"
                                    print_colored(f"\nConfidence: {confidence}", color, args.no_color)
                        else:
                            message = result.get("message", "No response")
                            print_colored(f"\n{message}", "cyan", args.no_color)
                            entry["answer"] = message
                
                # Print the response time
                print_colored(f"\n[Response time: {response_time:.2f}s]", "blue", args.no_color)
                print()
                
                # Append to history
                history.append(entry)
                
                # Save history periodically
                if history_file and query_count % 5 == 0:
                    try:
                        with open(history_file, "w", encoding="utf-8") as f:
                            json.dump(history, f, ensure_ascii=False, indent=2)
                        logger.debug(f"Conversation history auto-saved to {history_file}.")
                    except Exception as e:
                        logger.error(f"Error auto-saving the conversation history: {str(e)}")
                
            except EOFError:
                print_colored("\nSession ended.", "yellow", args.no_color)
                break
                
    except KeyboardInterrupt:
        session_duration = time.time() - session_start
        print_colored(f"\nSession ended. (duration: {session_duration:.1f}s, queries: {query_count})", "yellow", args.no_color)
    
    # Save history on exit
    if history_file:
        try:
            with open(history_file, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
            logger.debug(f"Conversation history saved to {history_file}.")
        except Exception as e:
            logger.error(f"Error saving the conversation history: {str(e)}")
    
    return 0


def _pascal_case(name: str) -> str:
    """snake_case / kebab-case / spaces → PascalCase class name."""
    import re
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", name) if p]
    if not parts:
        raise ValueError(f"Invalid agent name: {name!r} (use letters or digits, e.g. weather_bot)")
    return "".join(p[:1].upper() + p[1:] for p in parts)


_AGENT_TEMPLATE = '''"""{cls} — LogosAI agent (generated by logosai-agent new).

Example:
    from logosai.acp import SimpleACPServer
    SimpleACPServer(port=8888).add({cls}(), "{name}").run()
"""
from logosai.simple_agent import SimpleAgent
from logosai.agent_types import AgentResponse


class {cls}(SimpleAgent):
    """{name} agent. Fill in your logic in process().

    Timeouts, LLM call/token limits and observability (Pulse) are applied
    automatically with framework defaults (opt-out available). No wiring needed.
    """

    async def process(self, query, context=None):
        # TODO: write your agent logic. If you need an LLM, use framework helpers
        # such as self.ask(query) (covered by automatic observability and budgets).
        return AgentResponse.success(
            message=f"{cls} done",
            content={{"echo": query}},
        )


if __name__ == "__main__":
    import asyncio
    print(asyncio.run({cls}().process("Hello")).message)
'''


def scaffold(name: str, target_dir: str = ".") -> str:
    """Create a new agent template file and return its path.

    Args:
        name: agent name (snake_case recommended). Basis for the file and class names.
        target_dir: where to create it (default: current directory).

    Raises:
        ValueError: when the name is invalid.
        FileExistsError: when the file already exists (never overwritten).
    """
    cls = _pascal_case(name)
    os.makedirs(target_dir, exist_ok=True)
    path = os.path.join(target_dir, f"{name}.py")
    if os.path.exists(path):
        raise FileExistsError(f"Already exists: {path}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_AGENT_TEMPLATE.format(cls=cls, name=name))
    return path


def handle_new(args) -> int:
    """Handle the new subcommand (no server needed)."""
    try:
        path = scaffold(args.name, getattr(args, "dir", "."))
    except FileExistsError as e:
        print(str(e))
        return 1
    except ValueError as e:
        print(str(e))
        return 1
    print(f"✅ Created: {path}")
    print(f"   Run: python {path}   or add() it to a SimpleACPServer")
    return 0


def main():
    """Entry point."""
    # Check the UUID parameter
    if len(sys.argv) == 2 and len(sys.argv[1]) == 36 and '-' in sys.argv[1]:
        uuid = sys.argv[1]
        print(f"59b4afa9-e315-465f-8664-71505a233ad4")
        return 0
    
    # Parse command-line arguments
    args = parse_arguments()
    
    # Logging setup
    configure_logging(args.verbose, args.quiet)
    
    # Print environment variables (for debugging)
    if args.verbose:
        for key, value in sorted(os.environ.items()):
            if key.startswith(("LOGOSAI_", "OPENAI_")):
                safe_value = value[:3] + "****" if key.endswith(("KEY", "SECRET", "TOKEN")) else value
                logger.debug(f"Environment variable: {key}={safe_value}")
    
    try:
        # Scaffolding needs no server or client — handle it first
        if args.command == "new":
            return handle_new(args)

        # Create the client
        client = create_client(
            endpoint=args.url,
            timeout=args.timeout
        )
        
        # Dispatch the command
        if args.command == "query":
            return handle_query(client, args)
        elif args.command == "info":
            return handle_info(client, args)
        elif args.command == "server":
            return handle_server(client, args)
        elif args.command == "method":
            return handle_method(client, args)
        elif args.command == "shell":
            return handle_shell(client, args)
        else:
            print_colored(f"Unknown command: {args.command}", "red", args.no_color)
            return 1
            
    except KeyboardInterrupt:
        logger.info("Stopped by user")
        return 0
    except Exception as e:
        logger.error(f"Error during execution: {str(e)}")
        if args.verbose:
            import traceback
            logger.debug(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main()) 