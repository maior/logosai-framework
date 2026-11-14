#!/usr/bin/env python3
"""
CLI tool for registering LogosAI agents

This tool lets developers register an agent with the Agent Market using a JSON config file.
Agents can be registered without writing any extra code.
"""

import os
import sys
import json
import argparse
import logging
import asyncio
from pathlib import Path
from typing import Dict, Any, Optional, List

try:
    import httpx
except ImportError:
    print("Install the required package: pip install httpx")
    sys.exit(1)

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("agent-register")

# Defaults
DEFAULT_CONFIG_PATH = "agent_config.json"
DEFAULT_API_URL = "https://market.logosai.com/api/v1"
CONFIG_ENV_VAR = "LOGOSAI_CONFIG_PATH"
TOKEN_ENV_VAR = "LOGOSAI_API_TOKEN"


class AgentRegistrar:
    """Agent registration client."""
    
    def __init__(
        self, 
        api_url: str = DEFAULT_API_URL,
        api_token: Optional[str] = None,
        timeout: int = 30
    ):
        """
        Initialize the agent registrar.
        
        Args:
            api_url: API endpoint URL
            api_token: API auth token
            timeout: request timeout (seconds)
        """
        self.api_url = api_url
        self.api_token = api_token
        self.timeout = timeout
        self.client = httpx.AsyncClient(
            timeout=timeout,
            headers=self._build_headers()
        )
    
    def _build_headers(self) -> Dict[str, str]:
        """Build request headers."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
            
        return headers
    
    async def register_agent(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Register an agent with the API.
        
        Args:
            config: agent config dict
            
        Returns:
            The registration response
        """
        # Check required fields
        required_fields = ["name", "description", "version", "category_id"]
        missing = [field for field in required_fields if field not in config]
        
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")
        
        # API request
        url = f"{self.api_url}/agents"
        
        try:
            response = await self.client.post(url, json=config)
            response.raise_for_status()
            return response.json()
            
        except httpx.HTTPStatusError as e:
            error_msg = f"API error ({e.response.status_code}): "
            try:
                error_data = e.response.json()
                error_msg += json.dumps(error_data, ensure_ascii=False, indent=2)
            except (json.JSONDecodeError, ValueError):
                error_msg += e.response.text
                
            logger.error(error_msg)
            raise ValueError(error_msg) from e
            
        except httpx.RequestError as e:
            error_msg = f"Request error: {str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg) from e
    
    async def get_categories(self) -> List[Dict[str, Any]]:
        """
        Fetch the list of available agent categories.
        
        Returns:
            List of categories
        """
        url = f"{self.api_url}/agent-categories"
        
        try:
            response = await self.client.get(url)
            response.raise_for_status()
            return response.json()
            
        except httpx.HTTPStatusError as e:
            error_msg = f"API error while fetching categories ({e.response.status_code}): {e.response.text}"
            logger.error(error_msg)
            return []
            
        except httpx.RequestError as e:
            error_msg = f"Request error while fetching categories: {str(e)}"
            logger.error(error_msg)
            return []
    
    async def get_capabilities(self) -> List[Dict[str, Any]]:
        """
        Fetch the list of available agent capability tags.
        
        Returns:
            List of capability tags
        """
        url = f"{self.api_url}/agent-capabilities"
        
        try:
            response = await self.client.get(url)
            response.raise_for_status()
            return response.json()
            
        except httpx.HTTPStatusError as e:
            error_msg = f"API error while fetching capability tags ({e.response.status_code}): {e.response.text}"
            logger.error(error_msg)
            return []
            
        except httpx.RequestError as e:
            error_msg = f"Request error while fetching capability tags: {str(e)}"
            logger.error(error_msg)
            return []
    
    async def close(self):
        """Release resources."""
        await self.client.aclose()


async def init_config(output_path: str, force: bool = False) -> None:
    """
    Create a new agent config template.
    
    Args:
        output_path: output file path
        force: whether to overwrite an existing file
    """
    output_path = Path(output_path)
    
    if output_path.exists() and not force:
        logger.error(f"File already exists: {output_path}")
        print(f"Use --force to overwrite it.")
        return
    
    # Fetch agent categories and capabilities
    registrar = AgentRegistrar()
    
    try:
        categories = await registrar.get_categories()
        capabilities = await registrar.get_capabilities()
    finally:
        await registrar.close()
    
    # Build the template
    template = {
        "name": "My Awesome Agent",
        "agent_id": "my-awesome-agent",
        "description": "Write your agent description here.",
        "version": "1.0.0",
        "category_id": categories[0]["id"] if categories else 1,
        "available_categories": [
            {"id": cat["id"], "name": cat["name"], "slug": cat["slug"]}
            for cat in categories
        ],
        "capabilities": [cap["id"] for cap in capabilities[:2]] if capabilities else [],
        "available_capabilities": [
            {"id": cap["id"], "name": cap["name"], "slug": cap["slug"]}
            for cap in capabilities
        ],
        "implementation_type": "python",
        "repository_url": "https://github.com/yourusername/agent-repo",
        "documentation_url": "https://docs.yourdomain.com/agent",
        "is_public": True,
        "api_schema": {
            "openapi": "3.0.0",
            "info": {
                "title": "My Agent API",
                "version": "1.0.0"
            },
            "paths": {
                "/query": {
                    "post": {
                        "summary": "Send a query to the agent",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "query": {
                                                "type": "string"
                                            }
                                        }
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {
                                "description": "Successful response"
                            }
                        }
                    }
                }
            }
        },
        "config_schema": {
            "type": "object",
            "properties": {
                "max_results": {
                    "type": "integer",
                    "default": 5,
                    "description": "Maximum number of results to return"
                },
                "api_key": {
                    "type": "string",
                    "description": "External API key (if needed)"
                }
            }
        },
        "default_config": {
            "max_results": 5
        },
        "required_resources": {
            "memory": "512Mi",
            "cpu": "0.5",
            "gpu": None
        }
    }
    
    # Save the file
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(template, f, ensure_ascii=False, indent=2)
    
    logger.info(f"Template config file created: {output_path}")
    print(f"Edit this file, then register it: register-agent {output_path}")


async def register_from_file(config_path: str, api_url: str, api_token: str) -> None:
    """
    Load an agent config from a file and register it.
    
    Args:
        config_path: config file path
        api_url: API URL
        api_token: API token
    """
    config_path = Path(config_path)
    
    if not config_path.exists():
        logger.error(f"Config file not found: {config_path}")
        return
    
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except json.JSONDecodeError as e:
        logger.error(f"JSON parse error: {str(e)}")
        return
    except Exception as e:
        logger.error(f"File read error: {str(e)}")
        return
    
    # Strip meta fields
    if "available_categories" in config:
        del config["available_categories"]
    if "available_capabilities" in config:
        del config["available_capabilities"]
    
    # Register
    registrar = AgentRegistrar(api_url=api_url, api_token=api_token)
    
    try:
        result = await registrar.register_agent(config)
        logger.info("Agent registered successfully!")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        
    except ValueError as e:
        logger.error(f"Registration error: {str(e)}")
        
    finally:
        await registrar.close()


def main():
    """Entry point: handles the command-line interface."""
    parser = argparse.ArgumentParser(description="LogosAI agent registration tool")
    
    subparsers = parser.add_subparsers(dest="command", help="Command")
    
    # init command
    init_parser = subparsers.add_parser("init", help="Create a new agent config template")
    init_parser.add_argument("--output", "-o", default=DEFAULT_CONFIG_PATH, help="Output file path")
    init_parser.add_argument("--force", "-f", action="store_true", help="Overwrite an existing file")
    
    # register command
    register_parser = subparsers.add_parser("register", help="Register an agent")
    register_parser.add_argument("config", nargs="?", default=DEFAULT_CONFIG_PATH, help="Config file path")
    register_parser.add_argument("--api-url", "-u", default=DEFAULT_API_URL, help="API URL")
    register_parser.add_argument("--token", "-t", help="API token")
    
    args = parser.parse_args()
    
    # Load settings from environment variables
    config_path = os.getenv(CONFIG_ENV_VAR, DEFAULT_CONFIG_PATH)
    api_token = os.getenv(TOKEN_ENV_VAR)
    
    # Arguments take precedence
    if args.command == "init":
        output_path = args.output
        asyncio.run(init_config(output_path, args.force))
        
    elif args.command == "register":
        config_path = args.config or config_path
        api_url = args.api_url
        token = args.token or api_token
        
        if not token:
            logger.error(f"An API token is required. Pass --token or set the {TOKEN_ENV_VAR} environment variable.")
            return
            
        asyncio.run(register_from_file(config_path, api_url, token))
        
    else:
        parser.print_help()


if __name__ == "__main__":
    main() 