# Public Website

A small HTML and CSS site with a neighborhood journal as sample content. MeshAgent serves the files directly from room storage, and each deployment publishes a new revision when the content changes.

Edit `site/index.html` and `site/styles.css`. You can open the HTML file directly in a browser or run `python3 -m http.server --directory site 8080` and visit `http://localhost:8080`.

To publish it, sign in to MeshAgent, select your project, and use an existing room or create one.

```bash
meshagent rooms create website --if-not-exists
```

Set `sites[0].domain` in `.meshagent/deploy.yaml` to a hostname available to your project. Run `meshagent config get domains.pages` to find the deployment's pages domain.

```bash
meshagent deploy describe .
meshagent deploy . --room website
```

Open the URL printed by deploy. Run the same command after editing the site to publish a new revision.
