#!/usr/bin/env python3
"""
CLI tool for running a LogosAI ACP server

This module provides a command-line interface for running a LogosAI ACP server.
"""

import os
import sys
import logging
import argparse
from typing import Dict, Any, Optional

try:
    # Import the LogosAI ACP modules
    from logosai.acp import ACPServer, __version__
    from logosai import AgentConfig, AgentType
except ImportError as e:
    print(f"Could not import the LogosAI ACP modules: {str(e)}")
    sys.exit(1)

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("logosai-serve")


def parse_arguments():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="LogosAI ACP server runner",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    
    # Server settings
    parser.add_argument(
        "--host", 
        default="0.0.0.0", 
        help="Host address to bind the server to"
    )
    parser.add_argument(
        "--port", 
        type=int, 
        default=8080, 
        help="Server port"
    )
    parser.add_argument(
        "--path", 
        default="/jsonrpc", 
        help="JSON-RPC endpoint path"
    )
    
    # Agent settings
    parser.add_argument(
        "--agent-type", 
        default="llm_search", 
        help="Agent type to use (llm_search, internet_search, custom, ...)"
    )
    parser.add_argument(
        "--agent-name", 
        default="ACP Agent", 
        help="Agent name"
    )
    parser.add_argument(
        "--agent-description", 
        default="LogosAI agent exposed through the ACP server", 
        help="Agent description"
    )
    parser.add_argument(
        "--model", 
        default="gpt-3.5-turbo", 
        help="LLM model to use (for LLM agents)"
    )
    parser.add_argument(
        "--temperature", 
        type=float,
        default=0.7, 
        help="LLM temperature"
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
    
    # Version info
    parser.add_argument(
        "--version", 
        action="version", 
        version=f"LogosAI ACP Server v{__version__}",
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


def get_agent_type(type_name: str) -> AgentType:
    """
    Convert an agent type string to an AgentType enum.
    
    Args:
        type_name: agent type name
        
    Returns:
        AgentType: the matching AgentType enum value
    """
    type_mapping = {
        "llm_search": AgentType.LLM_SEARCH,
        "internet_search": AgentType.INTERNET_SEARCH,
        "task_classifier": AgentType.TASK_CLASSIFIER,
        "rag_search": AgentType.RAG_SEARCH,
        "shopping": AgentType.SHOPPING,
        "analysis": AgentType.ANALYSIS,
        "custom": AgentType.CUSTOM
    }
    
    return type_mapping.get(type_name.lower(), AgentType.CUSTOM)


def create_agent_config(args) -> AgentConfig:
    """
    Build the agent config from command-line arguments.
    
    Args:
        args: parsed command-line arguments
        
    Returns:
        AgentConfig: the agent config object
    """
    agent_type = get_agent_type(args.agent_type)
    
    # Agent settings
    config = AgentConfig(
        name=args.agent_name,
        agent_type=agent_type,
        description=args.agent_description,
        config={
            "model": args.model,
            "temperature": args.temperature
        }
    )
    
    return config


def main():
    """Entry point."""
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
    
    # Startup message
    logger.info(f"Starting LogosAI ACP server v{__version__}...")
    
    try:
        # Build the agent config
        agent_config = create_agent_config(args)
        
        # Create the server
        server = ACPServer(
            agent_type=args.agent_type,
            agent_config=agent_config,
            host=args.host,
            port=args.port,
            path=args.path,
            logger=logger
        )
        
        # Server start message
        logger.info(f"ACP server running at http://{args.host}:{args.port}{args.path}")
        logger.info(f"Agent: {args.agent_name} ({args.agent_type})")
        
        if args.host == "0.0.0.0":
            logger.info("Access URL: http://localhost:{port}{path} or http://<IP address>:{port}{path}".format(
                port=args.port, path=args.path
            ))
        
        logger.info("Press Ctrl+C to stop the server")
        
        # Start the server (foreground mode)
        server.start(background=False)
        
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        logger.error(f"Error while running the server: {str(e)}")
        if args.verbose:
            import traceback
            logger.debug(traceback.format_exc())
        return 1
    
    return 0


if __name__ == "__main__":
    sys.exit(main()) 