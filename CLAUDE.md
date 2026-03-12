# CLAUDE.md — compare-sfdc-mcp

## Purpose

This repo contains the test harness, infrastructure scripts, and documentation for the **SFDC MCP Server Comparison** project — evaluating the CData Salesforce MCP Server against the in-house `bizops-sam-salesforce-agent` (SAM plugin) for the SAM-SFDC Case Enrichment use case.

The two agent repos are cloned alongside this one but tracked independently:

```
~/compare-sfdc-mcp/
├── compare-sfdc-mcp/               ← this repo (github.com/jessemenning/compare-sfdc-mcp)
│   ├── CLAUDE.md
│   ├── test_harness.py
│   └── sfdc-infra/
├── bizops-sam-salesforce-agent/    ← github.com/SolaceDev/bizops-sam-salesforce-agent
└── salesforce-mcp-server-by-cdata/ ← github.com/CDataSoftware/salesforce-mcp-server-by-cdata
```

## Salesforce Orgs

| Alias | Org | Purpose |
|---|---|---|
| `jesse.menning@solace.com.jessedev` | `solacecorp--jessedev.sandbox.my.salesforce.com` | CData dev/testing |
| `orgfarm-d9cf0839d7-dev-ed.develop` | `jesse.menning610@agentforce.com` | Comparison test data |

Refresh OAuth token:
```bash
sf org display --target-org <alias> --verbose --json 2>/dev/null \
| python3 -c "import sys,json; print(json.load(sys.stdin)['result']['accessToken'])"
```

## CData MCP Server

- **JAR:** `../salesforce-mcp-server-by-cdata/target/CDataMCP-jar-with-dependencies.jar`
- **Config:** `../salesforce-mcp-server-by-cdata/salesforce.prp`
- **License:** `~/.CData/cdata.jdbc.salesforce.lic` (trial, activated with `jesse.menning@gmail.com`)
- **Registered in Claude Code:** `claude mcp list` → `salesforce-cdata`
- **Use `LoginURL=https://test.salesforce.com`** for sandbox/orgfarm — not the instance URL

## In-House Agent

- **Repo:** `../bizops-sam-salesforce-agent/` — see its `CLAUDE.md` for full detail
- **Install:** `sam plugin build && pip install dist/*.whl`
- **Blocker:** `Solace_AI_Implicit_Schema__mdt` CMDT not yet deployed to orgfarm

## Confluence Documentation

| Page | URL |
|---|---|
| Comparison overview + progress tracker | https://sol-jira.atlassian.net/spaces/CTOGrpDoc/pages/6041469098 |
| In-House Agent — Installation & Architecture | https://sol-jira.atlassian.net/pages/viewpage.action?pageId=6044942339 |
| CData — Installation & Troubleshooting | https://sol-jira.atlassian.net/pages/viewpage.action?pageId=6045827073 |
| Test Data Generation + Test Strategy | https://sol-jira.atlassian.net/pages/viewpage.action?pageId=6046023681 |
