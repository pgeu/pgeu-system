from pathlib import Path
from tempfile import TemporaryDirectory

from django.db import connection
from django.test import TestCase

from .djangomigrations import dump_expected_files


class ConstraintSchemaTests(TestCase):
    def test_constraint_dump_only_uses_the_current_schema(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE SCHEMA active_schema')
            cursor.execute('CREATE SCHEMA other_schema')
            cursor.execute('SET LOCAL search_path TO active_schema, other_schema')
            cursor.execute('''
                CREATE TABLE active_schema.projects (
                    id integer PRIMARY KEY,
                    code integer CONSTRAINT active_unique UNIQUE,
                    related_id integer CONSTRAINT active_foreign REFERENCES active_schema.projects(id)
                )
            ''')
            cursor.execute('''
                CREATE TABLE other_schema.projects (
                    id integer PRIMARY KEY,
                    code integer CONSTRAINT other_unique UNIQUE,
                    related_id integer CONSTRAINT other_foreign REFERENCES other_schema.projects(id)
                )
            ''')

        with TemporaryDirectory() as output:
            dump_expected_files(output)
            unique_constraints = (Path(output) / 'expected_unique_constraints.csv').read_text().splitlines()
            foreign_constraints = (Path(output) / 'expected_foreign_constraints.csv').read_text().splitlines()
            self.assertEqual(unique_constraints, ['projects\tactive_unique\t{code}'])
            self.assertEqual(foreign_constraints, ['projects\tprojects\trelated_id\tid\tactive_foreign'])
