import json
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionToolParam,
)

def build_search_function() -> list[ChatCompletionToolParam]:
    return [
        {
            "type": "function",
            "function": {
                "name": "search_database",
                "description": "Search PostgreSQL database with flexible query types",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "search_query": {
                            "type": "string",
                            "description": "Query string for search or description of what to find",
                        },
                        "query_type": {
                            "type": "string",
                            "enum": ["search", "count", "aggregate", "custom", "multi"],
                            "description": "Type of query to execute",
                            "default": "search"
                        },
                        "multi_queries": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "type": {
                                        "type": "string", 
                                        "enum": ["search", "count", "aggregate", "custom"],
                                        "description": "Type of sub-query"
                                    },
                                    "search_query": {
                                        "type": "string",
                                        "description": "Query string for this sub-query"
                                    },
                                    "description": {
                                        "type": "string",
                                        "description": "Description of what this sub-query does"
                                    },
                                    "group_by": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "description": "Columns to group by"
                                    },
                                    "agg_function": {
                                        "type": "string",
                                        "enum": ["COUNT", "SUM", "AVG", "MAX", "MIN"],
                                        "description": "Aggregation function"
                                    },
                                    "agg_column": {
                                        "type": "string",
                                        "description": "Column to aggregate"
                                    },
                                    "custom_query": {
                                        "type": "string",
                                        "description": "Raw SQL query"
                                    },
                                    "top": {
                                        "type": "integer",
                                        "description": "Number of results to return for search queries"
                                    },
                                    "limit": {
                                        "type": "integer",
                                        "description": "Limit for aggregate queries"
                                    },
                                    "order_by": {
                                        "type": "string",
                                        "description": "ORDER BY clause for aggregate queries"
                                    }
                                },
                                "required": ["type"]
                            },
                            "description": "List of queries for multi-query type"
                        },
                        "group_by": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Columns to group by for count/aggregate queries"
                        },
                        "agg_function": {
                            "type": "string",
                            "enum": ["COUNT", "SUM", "AVG", "MAX", "MIN"],
                            "description": "Aggregation function for aggregate queries"
                        },
                        "agg_column": {
                            "type": "string",
                            "description": "Column to aggregate for aggregate queries"
                        },
                        "custom_query": {
                            "type": "string",
                            "description": "Raw SQL query for custom query type"
                        },
                        "date_filter": {
                            "type": "object",
                            "description": "Filter search results based on the actual start time date",
                            "properties": {
                                "comparison_operator": {
                                    "type": "string",
                                    "description": "Operator to compare the column value, either '>', '<', '>=', '<=', '='",
                                },
                                "value": {
                                    "type": "string",
                                    "description": "Value to compare against, e.g. 2012-02-14",
                                },
                            },
                        },
                        "customer_filter": {
                            "type": "object",
                            "description": "Filter search results based on the affected customer",
                            "properties": {
                                "comparison_operator": {
                                    "type": "string",
                                    "description": "Operator to compare the column value, either '=' or '!='",
                                },
                                "value": {
                                    "type": "string",
                                    "description": "Value to compare against, e.g. CBSA",
                                },
                            },
                        },
                    },
                    "required": ["search_query"],
                },
            },
        }
    ]

def extract_search_arguments(original_user_query: str, chat_completion: ChatCompletion):
    response_message = chat_completion.choices[0].message
    search_query = None
    filters = []
    if response_message.tool_calls:
        for tool in response_message.tool_calls:
            if tool.type != "function":
                continue
            function = tool.function
            if function.name == "search_database":
                arg = json.loads(function.arguments)
                # Even though its required, search_query is not always specified
                search_query = arg.get("search_query", original_user_query)
                if "date_filter" in arg and arg["date_filter"] and isinstance(arg["date_filter"], dict):
                    date_filter = arg["date_filter"]
                    filters.append(
                        {
                            "column": "actual_start_time",
                            "comparison_operator": date_filter["comparison_operator"],
                            "value": date_filter["value"],
                        }
                    )
                if "customer_filter" in arg and arg["customer_filter"] and isinstance(arg["customer_filter"], dict):
                    customer_filter = arg["customer_filter"]
                    filters.append(
                        {
                            "column": "affected_customers",
                            "comparison_operator": customer_filter["comparison_operator"],
                            "value": customer_filter["value"],
                        }
                    )
    elif query_text := response_message.content:
        search_query = query_text.strip()
    return search_query, filters
