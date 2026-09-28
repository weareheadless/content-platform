(() => {
  const latitudeInput = document.querySelector('input[name="latitude"]');
  const longitudeInput = document.querySelector('input[name="longitude"]');
  const addressInput = document.querySelector('input[name="address"]');
  const mapFrame = document.querySelector("#google-map-preview");
  const statusElement = document.querySelector("#map-status");
  const searchResults = document.querySelector("#search-results");
  if (!latitudeInput || !longitudeInput) return;

  function showStatus(message, kind = "") {
    if (!statusElement) return;
    statusElement.textContent = message;
    statusElement.className = `map-status ${kind}`.trim();
  }

  function validPoint(lat, lng) {
    return Number.isFinite(lat) && Number.isFinite(lng) &&
      lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180;
  }

  function updatePreview(lat, lng) {
    if (!mapFrame) return;
    mapFrame.src = `https://www.google.com/maps?q=${lat},${lng}&z=17&output=embed`;
    mapFrame.hidden = false;
  }

  function setPoint(lat, lng, address = null) {
    if (!validPoint(lat, lng)) {
      showStatus("That is not a valid latitude/longitude pair.", "error");
      return;
    }
    latitudeInput.value = lat.toFixed(7);
    longitudeInput.value = lng.toFixed(7);
    if (addressInput && address !== null) addressInput.value = address;
    updatePreview(lat, lng);
    showStatus("Point selected. Confirm the Google Maps preview, then save to MCP.", "success");
  }

  document.querySelector("#map-url-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = document.querySelector("#map-url");
    const value = input.value.trim();
    if (!value) return;
    showStatus("Reading Google Maps URL...");
    try {
      const response = await fetch(`/api/parse-map-url?url=${encodeURIComponent(value)}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "No coordinates found.");
      setPoint(data.latitude, data.longitude);
    } catch (error) {
      showStatus(error.message, "error");
    }
  });

  document.querySelector("#google-search-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = document.querySelector("#google-search");
    const value = input.value.trim();
    if (!value) return;
    searchResults.innerHTML = "<p class=\"muted\">Searching Google...</p>";
    showStatus("Searching Google Maps...");
    try {
      const response = await fetch(`/api/google-search?q=${encodeURIComponent(value)}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "Google search failed.");
      searchResults.innerHTML = "";
      if (!data.results.length) {
        searchResults.innerHTML = "<p class=\"muted\">No Google results found. Try a more specific query or paste a map URL.</p>";
        showStatus("No Google results found.", "error");
        return;
      }
      data.results.forEach((result) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "search-result";
        button.innerHTML = `<strong></strong><small></small>`;
        button.querySelector("strong").textContent = result.name;
        button.querySelector("small").textContent = result.address;
        button.addEventListener("click", () => {
          setPoint(result.latitude, result.longitude, result.address);
          searchResults.innerHTML = "";
        });
        searchResults.appendChild(button);
      });
      showStatus("Choose the correct Google result to place the point.");
    } catch (error) {
      searchResults.innerHTML = "";
      showStatus(error.message, "error");
    }
  });
})();
