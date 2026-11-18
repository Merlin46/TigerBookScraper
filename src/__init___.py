from src.auth import get_authenticated_context

context = get_authenticated_context(headless=False) # Headless=False lets you watch the login & Duo prompt
page = context.new_page()
page.goto("https://collface.deptcpanel.princeton.edu/")
print("Title of page:", page.title())