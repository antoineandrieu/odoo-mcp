# Odoo loads this file as a manifest expression.
# ruff: noqa: B018
{
    "name": "MCP Gateway",
    "summary": "Run MCP calls with the Microsoft user's own Odoo access",
    "version": "18.0.1.0.0",
    "category": "Technical",
    "license": "LGPL-3",
    "depends": ["base_setup"],
    "data": [
        "data/ir_config_parameter.xml",
        "views/res_config_settings_views.xml",
    ],
    "installable": True,
    "application": False,
    "external_dependencies": {"python": ["cryptography"]},
}
