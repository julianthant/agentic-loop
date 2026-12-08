from dataclasses import fields


def known(cls, row):
    names = {field.name for field in fields(cls)}
    return {name: row[name] for name in row.keys() if name in names}
