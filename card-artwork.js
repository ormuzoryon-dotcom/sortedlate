(() => {
  const apiBase = 'https://sortedlate-git-325552691252.europe-west1.run.app';
  const button = document.getElementById('generate-artwork');
  const status = document.getElementById('status');
  const artwork = document.getElementById('card-artwork');
  const gemsLink = document.createElement('a');
  gemsLink.className = 'pay-link';
  gemsLink.href = `${apiBase}/special-gems`;
  gemsLink.textContent = '✦ Create premium Christmas artwork — from £4.99';
  button.insertAdjacentElement('afterend', gemsLink);
  let artworkUrl = '';

  button.addEventListener('click', async () => {
    const fields = Object.fromEntries(
      ['recipient', 'sender', 'gift', 'message'].map((id) => [id, document.getElementById(id).value]),
    );
    if (!fields.recipient.trim() || !fields.gift.trim()) {
      status.textContent = 'Enter a recipient and gift before generating the card.';
      return;
    }

    button.disabled = true;
    status.textContent = 'Creating artwork from your card details…';
    try {
      const response = await fetch(`${apiBase}/api/card-artwork`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(fields),
      });
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.error || 'Artwork generation unavailable');
      }

      const nextUrl = URL.createObjectURL(await response.blob());
      artwork.src = nextUrl;
      artwork.hidden = false;
      if (artworkUrl) URL.revokeObjectURL(artworkUrl);
      artworkUrl = nextUrl;
      status.textContent = 'Artwork added. Your exact card text remains editable.';
    } catch (error) {
      status.textContent = `Could not generate artwork: ${error.message}`;
    } finally {
      button.disabled = false;
    }
  });
})();
