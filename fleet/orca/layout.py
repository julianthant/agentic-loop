"""Resolve an Orca tab's terminal from its visual layout."""


def tab_terminal(layouts, title):
    handles = []

    def visit(node, in_tab):
        if isinstance(node, list):
            for item in node:
                visit(item, in_tab)
        elif isinstance(node, dict):
            if in_tab and node.get("type") == "terminal" and node.get("handle"):
                handles.append(node["handle"])
            for key, value in node.items():
                if key == "tabs":
                    for tab in value if isinstance(value, list) else []:
                        visit(tab.get("panes"), tab.get("title") == title)
                elif isinstance(value, (dict, list)):
                    visit(value, in_tab)

    visit(layouts, False)
    return handles[0] if len(handles) == 1 else None
