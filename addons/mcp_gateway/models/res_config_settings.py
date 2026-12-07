from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    mcp_gateway_tenant_id = fields.Char(
        string="Tenant ID",
        config_parameter="mcp_gateway.tenant_id",
    )
    mcp_gateway_audience = fields.Char(
        string="Audience",
        config_parameter="mcp_gateway.audience",
    )
    mcp_gateway_scope = fields.Char(
        string="Scope",
        config_parameter="mcp_gateway.scope",
    )
    mcp_gateway_read_only = fields.Boolean(
        string="Read only",
        config_parameter="mcp_gateway.read_only",
    )
    mcp_gateway_allowed_methods = fields.Char(
        string="Extra methods",
        config_parameter="mcp_gateway.allowed_methods",
    )
