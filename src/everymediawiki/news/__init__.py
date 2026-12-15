"""World News: a register of news websites and the publications responsible for them.

See Project:Analytics/World_News on Librarybase. The pipeline mirrors
EveryMediaWiki's: sources are staged as given (:mod:`.sources`, :mod:`.store`),
websites are checked (:mod:`.checker`), promoted when corroborated
(:mod:`.promote`), and matched to Wikidata (:mod:`.match`).
"""
