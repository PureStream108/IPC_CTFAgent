# Build context: frontend/. Serve the same root and /static paths as the application.
FROM busybox:1.36
COPY . /www/static/
RUN ln -s static/index.html /www/index.html
USER 65534:65534
EXPOSE 8080
CMD ["httpd", "-f", "-p", "8080", "-h", "/www"]
