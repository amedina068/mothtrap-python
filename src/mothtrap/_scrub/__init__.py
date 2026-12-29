"""The rules of the scrubber.

They are the rules of the Mothtrap server, and tests/filter-cases.json has the cases of the
server. ``keys`` tells which key has a secret. ``text``, ``fields``, ``jsontext``, ``logins``,
``webhooks`` and ``cards`` read a text. ``rules`` applies them to one place of an event.

The text comes from unknown people, and Python runs a regular expression with the global
lock. So each pattern reads a character a fixed number of times.
"""
