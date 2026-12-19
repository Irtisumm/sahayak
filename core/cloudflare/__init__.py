"""Optional Cloudflare edge integration (disabled by default).

Importing this package never imports an optional SDK, reads environment
configuration, or opens a network connection. The implemented slice is the
public static-site gateway: deterministic static files are uploaded to the
existing private R2 bucket through the accepted S3 transport/store, and a
Cloudflare Worker serves only manifest-allowlisted objects from that private
bucket. Local runtime, SQLite persistence, polling, and the R2 artifact archive
remain untouched.
"""
