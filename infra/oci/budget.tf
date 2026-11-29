# Cost alerts for the whole tenancy (the root compartment includes every
# child compartment, so other projects in this account are covered too).
# Always Free usage costs nothing, so any actual spend means something outside
# the free tier exists. The quotas in compartment.tf only guard this project's
# compartment; this budget is the only guard for the rest of the account.
#
# Oracle computes spend a few times a day and usage reaches billing with some
# delay, so an alert can arrive hours after the resource was created.

resource "oci_budget_budget" "tenancy" {
  compartment_id = var.tenancy_ocid
  display_name   = "tenancy-zero-spend"
  description    = "Alerts on any spend: everything in this tenancy should be Always Free"
  amount         = 1
  reset_period   = "MONTHLY"
  target_type    = "COMPARTMENT"
  targets        = [var.tenancy_ocid]
  freeform_tags  = local.tags
}

locals {
  # Escalating alerts. Each one fires once a month, when the month's spend
  # (actual or forecast) first crosses its threshold, in USD.
  budget_alerts = {
    any-actual-spend = {
      type      = "ACTUAL"
      threshold = 0.01
      message   = "OCI is charging money. Something outside Always Free exists: check Billing > Cost analysis."
    }
    forecast-over-1 = {
      type      = "FORECAST"
      threshold = 1
      message   = "OCI forecasts spend this month. Something outside Always Free exists: check Billing > Cost analysis."
    }
    actual-over-5 = {
      type      = "ACTUAL"
      threshold = 5
      message   = "OCI spend this month passed 5 USD. Find and delete the paid resource now: Billing > Cost analysis, grouped by service."
    }
    actual-over-20 = {
      type      = "ACTUAL"
      threshold = 20
      message   = "URGENT: OCI spend this month passed 20 USD. Something is billing continuously: Billing > Cost analysis, grouped by service and compartment."
    }
  }
}

resource "oci_budget_alert_rule" "this" {
  for_each = local.budget_alerts

  budget_id      = oci_budget_budget.tenancy.id
  display_name   = each.key
  type           = each.value.type
  threshold_type = "ABSOLUTE"
  threshold      = each.value.threshold
  recipients     = var.alert_email
  message        = each.value.message
  freeform_tags  = local.tags
}

moved {
  from = oci_budget_alert_rule.any_spend
  to   = oci_budget_alert_rule.this["any-actual-spend"]
}

moved {
  from = oci_budget_alert_rule.forecast
  to   = oci_budget_alert_rule.this["forecast-over-1"]
}
