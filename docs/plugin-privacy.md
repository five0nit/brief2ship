# Brief2Ship plugin privacy policy

Michael Costea publishes the free [Brief2Ship](https://github.com/five0nit/brief2ship) plugin for ChatGPT and compatible coding tools. This policy covers version 0.9.0.

## What the publisher receives

Brief2Ship has no publisher-operated backend, usage logs or analytics. Using the plugin does not send Michael Costea a copy of your chats, code, files or search history. He keeps no server-side record of those sessions. Anything you choose to post on the public support page is visible to others.

## Where your information goes

| Activity | What happens |
| --- | --- |
| Working in ChatGPT or another host | Your host processes the prompts, attachments and tool results you make available. Its account or workspace settings and policies govern retention and deletion. See [OpenAI’s privacy policy](https://openai.com/policies/privacy-policy/) for ChatGPT. |
| Finding reusable code | Public lookups can send generic search terms and public repository or package identifiers to GitHub, PyPI, npm, crates.io or Hugging Face. Checks for known vulnerabilities may send the public ecosystem, package name and version from PyPI, npm or crates.io to [OSV](https://osv.dev/). Repository inspection can also contact GitHub. |
| Reading public pages | When you request a page, the destination site receives the URL you request, including any query parameters. |

The bundled launcher ignores GitHub tokens from the environment. A search limited to local sources does not query public providers. If the host uses its own search or browsing tools, the corresponding services may process public queries and web addresses under their own policies.

External services may receive the connection’s IP address, request time and client information. Each service sets its own retention periods. Keep private names, credentials and customer information out of public queries and URLs. For confidential work, request an offline review and disable network access in the execution environment.

## Files you control

Project files, reports, test evidence and search caches can include your brief, local file paths and search results. They are stored in your execution environment, which may be a cloud workspace. They remain until you remove them or the environment clears them under its retention rules. The CLI can reuse eligible cached results for 24 hours. That window does not automatically delete the files.

Review archives before sharing. To remove working copies, delete the project records, output directories and caches you created. Manage chat history and uploaded files separately through your host.

## Questions and support

Use [GitHub Issues](https://github.com/five0nit/brief2ship/issues) for general questions. The publisher uses the username and details you share there to investigate and answer your request. GitHub hosts the public thread and it may remain visible after the issue closes. Share a minimal example with invented data. Never include secrets, private code or personal details. Edit your post on GitHub or ask a repository maintainer about removal. [GitHub’s privacy statement](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement) explains its data practices.
