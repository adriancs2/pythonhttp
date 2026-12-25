# pythonhttp

![pythonhttp - Zero dependency web framework](https://raw.githubusercontent.com/adriancs2/pythonhttp/refs/heads/main/docs/images/pythonhttp-new-web-framework-for-python.jpg)

A zero-dependency, production-grade HTTP/1.1 wire engine, web toolkit, and web server written in pure Python. Build a web application fast and easy. Built in alignment with official HTTP RFC specifications.

Handles all baseline web features required for building a web application:

- query string
- form post
- multipart, formData, file upload
- get request body text
- cookies
- access `Request` and `Response` either ambiently (`Request` / `Response`) or explicitly via `HttpContext`
- serving static files

## Documentation

- [Tier 1 Reference: `pythonhttp.core` Wire Engine](docs/1-pythonhttp-Wire-Engine.md)
- [Tier 2 Reference: `pythonhttp.web` Content Toolkit](docs/2-pythonhttp-Web-Toolkit.md)
- [Python Web Architecture Reference for `pythonhttp`](docs/Python-Web-Architecture-Reference-for-pythonhttp.md)

## Quick Example

The following demonstrates the a fixed port listening. However, dynamic port binding can be handled via the `PORT` environment variable (supports ports assigned dynamically from the outside)

```python
from pythonhttp import Request, Response, WebApp


def main():
    # Listening Port: 8080
    # http://localhost:8080/
    WebApp.run(8080, on_request)


def on_request():
    path = Request.path.lower()

    match path:
        case "/" | "/home":
            handle_home()
        case "/about":
            handle_about()
        case "/contact":
            handle_contact()
        case _:
            handle_not_found()


def handle_home():
    html = """
    <html>
        <head>
            <title>hello</title>
        </head>
        <body>
            <h1>Welcome Home</h1>
            <a href="/">Home</a>
            <a href="/about">About</a>
            <a href="/contact">Contact</a>
        </body>
    </html>
    """
    Response.write(html)


def handle_about():
    html = """
    <html>
        <head>
            <title>hello</title>
        </head>
        <body>
            <h1>About Us</h1>
            <a href="/">Home</a>
            <a href="/about">About</a>
            <a href="/contact">Contact</a>
        </body>
    </html>
    """
    Response.write(html)


def handle_contact():
    html = """
    <html>
        <head>
            <title>Contact</title>
        </head>
        <body>
            <h1>Contact</h1>
            <a href="/">Home</a>
            <a href="/about">About</a>
            <a href="/contact">Contact</a>
        </body>
    </html>
    """
    Response.write(html)


def handle_not_found():
    html = """
    <html>
        <head>
            <title>404 Not Found</title>
        </head>
        <body>
            <h1>404 Not Found</h1>
            <a href="/">Home</a>
            <a href="/about">About</a>
            <a href="/contact">Contact</a>
        </body>
    </html>
    """
    Response.status_code = 404
    Response.write(html)


if __name__ == "__main__":
    main()
```

## Ambient vs. Explicit Access

Access request and response data directly through the ambient `Request` and `Response` objects anywhere in your call stack, or explicitly through `HttpContext`:

```python
# Ambient style (no context parameter needed)
def on_request():
    name = Request.query_string["name"]
    Response.write(f"Hello {name}")

# Explicit style (via HttpContext)
def on_request(ctx):
    name = ctx.request.query_string["name"]
    ctx.response.write(f"Hello {name}")
```

## Running Tests

```powershell
python -m unittest discover -s tests -v
```

## License

The Unlicense (public domain).
