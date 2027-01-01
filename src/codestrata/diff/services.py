"""Which code connects to a database or to an AI service, from its imports and addresses alone.

Nothing is run, no environment is read and no address is opened. A service is known by the name of
its library, or by a fixed address in a text of the code. So a connection that comes from a setting
is not seen. A name in a comment is none.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from enum import StrEnum
from functools import cache
from typing import NamedTuple

from codestrata.contracts import DATASTORE_PREFIX

AI_PREFIX = "ai:"


class ServiceKind(StrEnum):
    DATASTORE = "datastore"
    AI_PROVIDER = "ai_provider"


class Service(NamedTuple):
    kind: ServiceKind
    name: str

    @property
    def target(self) -> str:
        """The end of a link in the graph, such as `datastore:postgresql`."""

        prefix = DATASTORE_PREFIX if self.kind is ServiceKind.DATASTORE else AI_PREFIX
        return prefix + re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")


class Contact(NamedTuple):
    """A place in the code that reaches a service."""

    service: Service
    line: int
    via: str  # a name from this file, never a text of the code


# By family of languages: the start of a module name, up to a separator. The longest one counts.
_DATASTORES = {
    "python": {
        "PostgreSQL": "psycopg psycopg2 asyncpg pg8000 aiopg",
        "MySQL": "MySQLdb pymysql mysql.connector aiomysql",
        "SQLite": "sqlite3 aiosqlite",
        "SQL Server": "pymssql",
        "Oracle Database": "cx_Oracle oracledb",
        "ODBC database": "pyodbc aioodbc",
        "SQL database": "sqlalchemy sqlmodel peewee tortoise pony.orm",
        "MongoDB": "pymongo motor mongoengine beanie",
        "Redis": "redis aioredis valkey",
        "Memcached": "memcache pymemcache pylibmc",
        "Cassandra": "cassandra",
        "Elasticsearch": "elasticsearch elasticsearch_dsl",
        "OpenSearch": "opensearchpy",
        "Neo4j": "neo4j",
        "Snowflake": "snowflake.connector snowflake.sqlalchemy",
        "ClickHouse": "clickhouse_driver clickhouse_connect",
        "BigQuery": "google.cloud.bigquery",
        "Firestore": "google.cloud.firestore",
        "Spanner": "google.cloud.spanner",
        "Azure Cosmos DB": "azure.cosmos",
        "DynamoDB": "pynamodb",
        "Pinecone": "pinecone",
        "Qdrant": "qdrant_client",
        "Chroma": "chromadb",
        "Weaviate": "weaviate",
        "Milvus": "pymilvus",
    },
    "script": {
        "PostgreSQL": "pg pg-promise postgres @neondatabase/serverless @vercel/postgres",
        "MySQL": "mysql mysql2 mariadb @planetscale/database",
        "SQLite": "sqlite sqlite3 better-sqlite3 @libsql/client",
        "SQL Server": "mssql tedious",
        "Oracle Database": "oracledb",
        "SQL database": "@prisma/client typeorm sequelize knex drizzle-orm kysely @mikro-orm/core",
        "MongoDB": "mongodb mongoose",
        "Redis": "redis ioredis @redis/client @upstash/redis @vercel/kv",
        "Memcached": "memcached memjs",
        "Cassandra": "cassandra-driver",
        "Elasticsearch": "@elastic/elasticsearch",
        "OpenSearch": "@opensearch-project/opensearch",
        "Neo4j": "neo4j-driver",
        "Snowflake": "snowflake-sdk",
        "ClickHouse": "@clickhouse/client",
        "BigQuery": "@google-cloud/bigquery",
        "Firestore": "@google-cloud/firestore firebase/firestore firebase-admin/firestore",
        "Spanner": "@google-cloud/spanner",
        "Azure Cosmos DB": "@azure/cosmos",
        "DynamoDB": "@aws-sdk/client-dynamodb @aws-sdk/lib-dynamodb dynamoose",
        "Supabase": "@supabase/supabase-js",
        "Pinecone": "@pinecone-database/pinecone",
        "Qdrant": "@qdrant/js-client-rest",
        "Chroma": "chromadb",
        "Weaviate": "weaviate-client",
    },
    "java": {
        "SQL database": "java.sql javax.sql org.hibernate jakarta.persistence javax.persistence "
        "org.springframework.jdbc org.springframework.data.jpa org.jooq org.apache.ibatis",
        "PostgreSQL": "org.postgresql",
        "MySQL": "com.mysql",
        "MongoDB": "com.mongodb org.springframework.data.mongodb",
        "Redis": "redis.clients io.lettuce org.redisson org.springframework.data.redis",
        "Cassandra": "com.datastax",
        "Elasticsearch": "co.elastic.clients org.elasticsearch",
        "Neo4j": "org.neo4j.driver",
        "BigQuery": "com.google.cloud.bigquery",
        "Firestore": "com.google.cloud.firestore",
        "Azure Cosmos DB": "com.azure.cosmos",
        "DynamoDB": "software.amazon.awssdk.services.dynamodb com.amazonaws.services.dynamodbv2",
    },
    "csharp": {
        "PostgreSQL": "Npgsql",
        "MySQL": "MySql.Data MySqlConnector",
        "SQLite": "Microsoft.Data.Sqlite System.Data.SQLite",
        "SQL Server": "System.Data.SqlClient Microsoft.Data.SqlClient",
        "SQL database": "Microsoft.EntityFrameworkCore System.Data.Entity Dapper NHibernate",
        "MongoDB": "MongoDB.Driver",
        "Redis": "StackExchange.Redis",
        "Cassandra": "Cassandra",
        "Elasticsearch": "Elastic.Clients.Elasticsearch Nest",
        "Neo4j": "Neo4j.Driver",
        "Azure Cosmos DB": "Microsoft.Azure.Cosmos",
        "DynamoDB": "Amazon.DynamoDBv2",
    },
    "php": {
        "PostgreSQL": "pg_connect",
        "SQL database": "PDO Doctrine.DBAL Doctrine.ORM Illuminate.Database "
        "Illuminate.Support.Facades.DB",
        "MySQL": "mysqli mysqli_connect",
        "MongoDB": "MongoDB",
        "Redis": "Predis Redis Illuminate.Support.Facades.Redis",
        "Elasticsearch": "Elastic.Elasticsearch Elasticsearch",
    },
}
_AI = {
    "python": {
        "OpenAI": "openai langchain_openai",
        "Anthropic": "anthropic langchain_anthropic",
        "Google Gemini": "google.generativeai google.genai langchain_google_genai",
        "Google Vertex AI": "vertexai google.cloud.aiplatform langchain_google_vertexai",
        "AWS Bedrock": "langchain_aws",
        "LangChain": "langchain langchain_core langchain_community langgraph",
    },
    "script": {
        "OpenAI": "openai @ai-sdk/openai @langchain/openai",
        "Anthropic": "@anthropic-ai/sdk @ai-sdk/anthropic @langchain/anthropic",
        "Azure OpenAI": "@azure/openai @ai-sdk/azure",
        "Google Gemini": "@google/generative-ai @google/genai @ai-sdk/google "
        "@langchain/google-genai",
        "Google Vertex AI": "@google-cloud/vertexai @google-cloud/aiplatform "
        "@ai-sdk/google-vertex @langchain/google-vertexai",
        "AWS Bedrock": "@aws-sdk/client-bedrock-runtime @aws-sdk/client-bedrock-agent-runtime "
        "@anthropic-ai/bedrock-sdk @ai-sdk/amazon-bedrock @langchain/aws",
        "LangChain": "langchain @langchain",
        "Vercel AI SDK": "ai @ai-sdk",
    },
    "java": {
        "OpenAI": "com.openai com.theokanning.openai",
        "Anthropic": "com.anthropic",
        "Azure OpenAI": "com.azure.ai.openai",
        "Google Gemini": "com.google.genai",
        "Google Vertex AI": "com.google.cloud.vertexai com.google.cloud.aiplatform",
        "AWS Bedrock": "software.amazon.awssdk.services.bedrockruntime",
        "LangChain": "dev.langchain4j",
    },
    "csharp": {
        "OpenAI": "OpenAI",
        "Anthropic": "Anthropic",
        "Azure OpenAI": "Azure.AI.OpenAI",
        "Google Gemini": "Google.GenAI",
        "Google Vertex AI": "Google.Cloud.AIPlatform Google.Cloud.VertexAI",
        "AWS Bedrock": "Amazon.BedrockRuntime",
        "LangChain": "LangChain",
    },
    "php": {
        "OpenAI": "OpenAI",
        "Anthropic": "Anthropic",
        "Google Gemini": "Gemini",
        "AWS Bedrock": "Aws.BedrockRuntime",
        "LangChain": "LLPhant",
    },
}
# One library, two services: the name that is imported says which one.
_NAMES = {
    ("OpenAI", "AzureOpenAI"): "Azure OpenAI",
    ("OpenAI", "AsyncAzureOpenAI"): "Azure OpenAI",
    ("OpenAI", "AzureChatOpenAI"): "Azure OpenAI",
    ("OpenAI", "AzureOpenAIEmbeddings"): "Azure OpenAI",
    ("Anthropic", "AnthropicBedrock"): "AWS Bedrock",
    ("Anthropic", "AsyncAnthropicBedrock"): "AWS Bedrock",
    ("Anthropic", "AnthropicVertex"): "Google Vertex AI",
    ("Anthropic", "AsyncAnthropicVertex"): "Google Vertex AI",
}
# Fixed addresses and names at the start of a text in the code.
_DATA, _MODEL = ServiceKind.DATASTORE, ServiceKind.AI_PROVIDER
_HOST = r"[\"'`](?:https?://)?"
_TEXTS = (
    (_MODEL, "OpenAI", _HOST + r"api\.openai\.com\b", "the address api.openai.com"),
    (
        _MODEL,
        "Azure OpenAI",
        r"[\"'`]https?://[^\s\"'`/]{1,100}\.openai\.azure\.com\b",
        "an address of openai.azure.com",
    ),
    (_MODEL, "Anthropic", _HOST + r"api\.anthropic\.com\b", "the address api.anthropic.com"),
    (
        _MODEL,
        "Google Gemini",
        _HOST + r"generativelanguage\.googleapis\.com\b",
        "the address generativelanguage.googleapis.com",
    ),
    (
        _MODEL,
        "Google Vertex AI",
        r"[\"'`](?:https?://)?[^\s\"'`/]{0,60}aiplatform\.googleapis\.com\b",
        "an address of aiplatform.googleapis.com",
    ),
    (
        _MODEL,
        "AWS Bedrock",
        r"[\"'`](?:https?://)?bedrock(?:-agent)?-runtime(?:[\"'`]|\.)",
        "the name bedrock-runtime",
    ),
    (_DATA, "DynamoDB", r"\b(?:client|resource)\(\s*[\"']dynamodb[\"']", "the name dynamodb"),
    *(
        (_DATA, name, rf"(?i)[\"'`](?:jdbc:)?(?:{scheme})://", f"an address of {name}")
        for name, scheme in (
            ("PostgreSQL", r"postgres(?:ql)?(?:\+\w{1,20})?"),
            ("MySQL", r"(?:mysql|mariadb)(?:\+\w{1,20})?"),
            ("SQL Server", r"(?:mssql|sqlserver)(?:\+\w{1,20})?"),
            ("MongoDB", r"mongodb(?:\+srv)?"),
            ("Redis", r"rediss?"),
        )
    ),
)


@cache
def _modules(family: str) -> dict[str, Service]:
    return {
        module: Service(kind, name)
        for kind, table in ((_DATA, _DATASTORES), (_MODEL, _AI))
        for name, modules in table.get(family, {}).items()
        for module in modules.split()
    }


def service_of(family: str, module: str, name: str = "") -> tuple[Service, str] | None:
    """The service behind an imported module, and the name in the list that it was found by."""

    if family == "php":
        module = module.strip(".")
    if not module or module.startswith("."):
        return None  # a file next to this one
    known = _modules(family)
    module = module.replace("\\", ".") if family != "script" else module.removeprefix("node:")
    ends = [match.start() for match in re.finditer(r"/" if family == "script" else r"\.", module)]
    # `from google.cloud import bigquery` names the module in two parts.
    names = [f"{module}.{name}"] if name and family != "script" else []
    for start in (*names, module, *(module[:end] for end in reversed(ends))):
        if service := known.get(start):
            other = _NAMES.get((service.name, name))
            return (service._replace(name=other) if other else service), start
    return None


# What PHP can use without an import. Other names can be a class of the same namespace.
_BUILT_IN = frozenset({"PDO", "mysqli", "mysqli_connect", "pg_connect"})


def called_service(module: str, name: str) -> tuple[Service, str] | None:
    """The service behind a call in PHP, such as `new \\PDO()` or `\\OpenAI::client()`."""

    if module.strip("."):
        return service_of("php", module) if module.startswith(".") else None
    return service_of("php", name) if module or name in _BUILT_IN else None


def texts_with_service(code: str) -> Iterator[Contact]:
    """Services whose address stands in the code. `code` must have no comments any more."""

    for kind, name, pattern, via in _TEXTS:
        if match := re.search(pattern, code):
            yield Contact(Service(kind, name), code.count("\n", 0, match.start()) + 1, via)


def first_contacts(contacts: Iterable[Contact]) -> dict[Service, Contact]:
    """The first place for each service."""

    found: dict[Service, Contact] = {}
    for contact in sorted(contacts, key=lambda item: (item.line, item.service, item.via)):
        found.setdefault(contact.service, contact)
    return found
