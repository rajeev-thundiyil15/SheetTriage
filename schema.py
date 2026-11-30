from __future__ import annotations
import json
from pathlib import Path
from typing import Literal, Optional
from pydantic import BaseModel


class ColumnSchema(BaseModel):
    dtype: Literal["int", "float", "str", "date"]
    nullable: bool = False
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    allowed_values: Optional[list[str]] = None
    pattern: Optional[str] = None  # regex
    date_format: Optional[Literal["YMD", "DMY", "MDY"]] = None  # unset: ambiguous dates get flagged


class RowRule(BaseModel):
    """A rule about how the values in one row fit together, which no single column's rules can say.

    compare:       column <op> other, both numbers or both dates (check_out > check_in)
    sum, product:  column equals the sum or product of parts, give or take rounding (total = quantity * price)
    one_value_per: rows with the same value in `other` have the same value in `column`
                   (one customer_name per email)
    Breaks are flagged on `column`, never fixed: a rule can't say which of the values is wrong."""
    kind: Literal["compare", "sum", "product", "one_value_per"]
    column: str
    op: Optional[Literal["<", "<=", ">", ">=", "=", "!="]] = None
    other: Optional[str] = None
    parts: Optional[list[str]] = None
    description: str = ""


class DataSchema(BaseModel):
    name: str
    columns: dict[str, ColumnSchema]
    row_rules: list[RowRule] = []

    @classmethod
    def from_json_file(cls, path: str) -> "DataSchema":
        """Load a schema from a JSON file. See schema/employees.json for the format."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(data)

    def to_description(self) -> str:
        """Returns a plain-English description Claude can read."""
        lines = [f"Schema: {self.name}", ""]
        for col, spec in self.columns.items():
            parts = [f"  {col}: {spec.dtype}"]
            if not spec.nullable:
                parts.append("required (no nulls)")
            if spec.min_value is not None:
                parts.append(f"min={spec.min_value}")
            if spec.max_value is not None:
                parts.append(f"max={spec.max_value}")
            if spec.allowed_values:
                parts.append(f"one of {spec.allowed_values}")
            if spec.pattern:
                parts.append(f"pattern={spec.pattern}")
            if spec.date_format:
                parts.append(f"date_format={spec.date_format}")
            lines.append(", ".join(parts))
        if self.row_rules:
            lines += ["", "Row rules (checked across columns by check_row_rules):"]
            lines += [f"  - {rule.description or rule.kind}" for rule in self.row_rules]
        return "\n".join(lines)


EMPLOYEE_SCHEMA = DataSchema(
    name="employees",
    columns={
        "id": ColumnSchema(dtype="int", nullable=False),
        "name": ColumnSchema(dtype="str", nullable=False),
        "email": ColumnSchema(dtype="str", nullable=False, pattern=r".+@.+\..+"),
        "age": ColumnSchema(dtype="int", nullable=False, min_value=18, max_value=100),
        "salary": ColumnSchema(dtype="float", nullable=False, min_value=0),
        "department": ColumnSchema(
            dtype="str",
            nullable=False,
            allowed_values=["Engineering", "Sales", "Marketing", "HR", "Finance"],
        ),
        "start_date": ColumnSchema(dtype="date", nullable=False),
    },
)
