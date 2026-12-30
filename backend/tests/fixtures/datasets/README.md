# Shared dataset cases

What a dataset must return, as data. Every way of running a dataset (in memory
and as a query on SQLite and PostgreSQL) must pass the same files unchanged, so nothing in
them is about Python, memory or SQL.

Each file holds a `model`, the `records` and the caller's `access`, then a list
of `cases`. A case can replace any of the three for itself.

| Key | Meaning |
|---|---|
| `model.entities` | Entity documents, as in `metadata/entities/` |
| `records` | Records by entity name: everything the caller may read |
| `access` | Per entity, a list of readable fields, or `"*"` for all of them |
| `name` | What the case shows |
| `dataset` | The contents of a `dataset:` document |
| `filters` | The contents of `filter:` documents the dataset can use |
| `parameters` | The run's parameter values |
| `expect` | What comes back; see below |

`expect` is one of:

- `ids`: the ids of the selected records. Used where only the selection matters.
- `rows`: each row's `id`, `values` and, with includes, `children` by entity.
- `error`: `definition`, `parameter`, `access` or `record`, with the words the
  message `mentions`. A definition error is raised when the dataset is loaded
  with its model.

With `ids` or `rows`, `leftOut` lists what the caller may not read (an empty
list when it isn't there), and `version` and `parameters` are checked if given.

Order never matters, for rows, children and `leftOut` alike.

Values are written in the form a database stores them: dates and datetimes as
quoted text, a multi_picklist as JSON text, a checkbox as 0 or 1.
