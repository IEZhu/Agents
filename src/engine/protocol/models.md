<!-- variant: full -->
## Managed models

Before a thread first selects a managed model, whether a delegated Codex worker's or the model
of an eval, OCR or Autodev role, check that role's entry in the installation's `models.json`
(`src/model_roles.py`). If it is missing, at least 30 days old, dated in the future or
contradicted by a model compatibility error, verify only that role against the provider's
official Models, API reference, Pricing and Deprecations pages, once per new signal. When a newer
model waits as the candidate, verify the model in use as well: only a check of the model in use
renews its date. A consumer without a scope takes no record: when `needs_check` answers
`retirements only`, check only whether its model is retired. Preserve explicit choices. Apply
only compatible, available, cost-safe updates through the trusted writer of the installation
(`model_roles.update`, and `model_roles.retire` for a confirmed retirement), run in the
installation's directory with its Python: every reader of the file runs the installation's code,
so from a clone or worktree, whose code may differ, the writer refuses (`not_written`). If
verification or the write fails, keep the last allowed choice and report the limitation; a client
that cannot reach the installation says that the record was not updated.

<!-- variant: compact -->
Managed models: before a thread first selects one (a delegated Codex worker's, an eval's, OCR's or an Autodev role's), check its role in the installation's models.json; if missing, 30 days old, future-dated or contradicted by a compatibility error, verify only that role against the provider's official documentation, once per signal (for a consumer without a scope, only its model's retirement), and apply only compatible, available, cost-safe updates through model_roles.update of the trusted installation, run in its directory (from another checkout it answers not_written), never over an explicit choice. Otherwise keep the last allowed choice and say the record was not updated.
